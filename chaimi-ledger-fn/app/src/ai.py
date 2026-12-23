"""AI 记账（DESIGN 六章）：自然语言记账 / 小票图片 / 月度分析 / 对话查账 + 导入分类批量兜底。

隐私哲学：账本明细不出网——只发用户一句话/一张图/聚合统计；分类兜底只发
「一级分类+子类清单+备注/商户/金额」。
"""
from __future__ import annotations

import base64
import datetime
import json
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterator

from openai import OpenAI

import applog
import config
import db as dbm
from import_common import _chunks, cents_loose, yuan_to_cents

_log = applog.get("ai")   # 批处理决策日志：每次兜底的行数/批数/耗时直接可读（日志包排查用）

# 记账规则版本：随 ai.py 变更升级，由 server 启动日志打印（applog.setup 之后），
# 用于核对线上跑的是不是新代码——模块 import 早于 setup，此处打印只会进 stderr 不落盘
RULES_VERSION = "1.1.13"


_NO_KEY_HINT = ("未配置 LLM Key：请到「设置」页填写 API Key。"
                "配置后可用：一句话智能记账（自动分类、礼金人名识别、时段时间）、"
                "小票拍照记账、月度分析、对话查账；未配置时记账仅本地规则兜底，日期为今天。")

# 上游 LLM 报错 → 用户可读中文（"Error code: 400 - {...Arrearage...}" 这类原文用户看不懂；
# 按子串匹配，命中给定向提示，未命中原样截断附在通用提示后便于排查）
_ERR_ZH = (
    ("arrearage", "LLM 服务账户欠费（阿里云百炼）：请到百炼控制台「费用中心」结清欠费后重试，"
                  "或在设置页更换服务商 Key（智谱 / DeepSeek / 本地模型）"),
    ("invalid_api_key", "API Key 无效或已过期：请到设置页检查 Key 是否填对"),
    ("incorrect api key", "API Key 无效或已过期：请到设置页检查 Key 是否填对"),
    ("model_not_exist", "所选模型不存在或无权限使用：请到设置页重新选择模型"),
    ("rate limit", "请求太频繁或额度用尽：请稍后再试"),
    ("timeout", "请求模型服务超时：请检查网络后重试"),
    ("timed out", "请求模型服务超时：请检查网络后重试"),
    ("connection", "无法连接模型服务：请检查网络或本地模型服务是否在线"),
)


def _zh_error(e) -> str:
    raw = str(e)
    low = raw.lower()
    for key, zh in _ERR_ZH:
        if key in low:
            return zh
    return "AI 服务异常：" + raw[:200]


def _client(vl: bool = False, max_retries: int = 1) -> OpenAI | None:
    """LLM 客户端：vl=False 文本模型；vl=True 视觉（小票 OCR）——vl_base_url/vl_api_key
    配了就用独立的，否则共用文本的。无可用 Key 返回 None（调用方按「未配置」兜底）。
    max_retries：导入批处理传 0（受总时限约束，见 _IMPORT_AI_BUDGET）。"""
    sec = config.load().get("llm", {})
    key = (sec.get("vl_api_key") or sec.get("api_key")) if vl else sec.get("api_key")
    if not key:
        return None
    base = (sec.get("vl_base_url") or sec["base_url"]) if vl else sec["base_url"]
    return OpenAI(base_url=base, api_key=key, timeout=_LLM_TIMEOUT, max_retries=max_retries)


def _host(url: str) -> str:
    """base_url → 域名(剥协议/路径/端口,Ollama 等本地地址带端口)。空值给 ? 供错误信息占位"""
    return (url or "").split("//")[-1].split("/")[0].split(":")[0] or "?"


# 业务客户端统一超时/重试上限：openai 库默认 600s×2 重试——一次挂起的上游会占住
# iLink 单线程轮询循环（该 bot 全部消息停摆）、per-user 锁与 FastAPI 同步线程池令牌
# 数十分钟。30s 对一句话记账/查账绰绰有余（_list_models 的 5s 探测独立于此）。
_LLM_TIMEOUT = 30

# 导入预览 AI 兜底（分类 + 名称）的总时限（秒）：预览请求同步挂着 LLM 调用，而飞牛网关约 60s
# 掐断请求——此前每批 30s×重试 1 次、收支两组串行再接名称兜底，最坏 2~3 分钟，整个预览直接失败。
# 现在所有批次并发、单批超时=总时限剩余、不重试；留 ~20s 给解析/建预览/传输
_IMPORT_AI_BUDGET = 40


# ---------- 模型自检（启动后台）：经 /models 核对配置模型是否仍存在，不在按候选序切换 ----------

# 各预设服务商（settings.js LLM_PRESETS）的候选模型序，前者优先；列表外的 id 不匹配自然跳过。
# 服务商下线旧模型（如百炼 2026-10-10 下线一代 qwen-vl-*）时按此自动换新
_MODEL_RANKS = {
    "dashscope.aliyuncs.com": {
        "txt": ("qwen-plus", "qwen3.7-plus", "qwen3.8-plus", "qwen3.8-flash", "qwen-turbo"),
        "vl": ("qwen3-vl-plus", "qwen3-vl-max", "qwen3-vl-flash", "qwen-vl-max", "qwen-vl-plus"),
    },
    "open.bigmodel.cn": {
        "txt": ("glm-4-air", "glm-4-flash", "glm-4-plus"),
        "vl": ("glm-4v-flash", "glm-4v-plus"),
    },
    "api.deepseek.com": {
        "txt": ("deepseek-chat", "deepseek-reasoner"),
        # 2026-08 DeepSeek 上线视觉（官方指南：deepseek-flash 收图；旧名 v4-flash-vision-exp
        # 已弃用但仍承接请求），与图示的 deepseek-chat/V3-0324 文本映射并存
        "vl": ("deepseek-flash", "deepseek-v4-flash-vision-exp"),
    },
}

# 预设发布时视觉默认为空的服务商域名：这些域上存量配置的空 vl_model 是「当时没有」
# 而非「用户关闭」，服务商上线视觉后 ensure_models 据此回填
_VL_BACKFILL_HOSTS = {"api.deepseek.com"}


def _list_models(base_url: str, api_key: str) -> list[str] | None:
    """OpenAI 兼容 GET /models。失败（不支持/网络/Key）返回 None=无法核对，调用方保持原配置。"""
    try:
        client = OpenAI(base_url=base_url, api_key=api_key, timeout=5, max_retries=0)
        return [m.id for m in client.models.list()]
    except Exception:
        return None


def ensure_models() -> list[str]:
    """核对配置的文本/视觉模型在服务商可用列表里是否仍存在；不在则按候选序切到
    第一个存在的并落盘。返回日志行（无变更为空）。未知服务商不猜、无法核对不动。
    视觉额外一条：vl_model 为空且服务商在 _VL_BACKFILL_HOSTS（曾以「无视觉」发布的
    预设域）时，空=当时没有而非用户关闭，按候选序回填。"""
    cfg = config.load()
    llm = cfg["llm"]
    notes: list[str] = []

    def pick(kind: str, model: str, base_url: str, key: str, backfill: bool = False) -> str | None:
        host = _host(base_url)
        ranks = _MODEL_RANKS.get(host)
        if not ranks or not key or (not model and not (backfill and kind == "vl"
                                                       and host in _VL_BACKFILL_HOSTS)):
            return None
        ids = _list_models(base_url, key)
        if model and (ids is None or model in ids):
            return None
        return next((c for c in ranks[kind] if ids and c in ids), None)

    new_txt = pick("txt", llm.get("model") or "", llm["base_url"], llm.get("api_key") or "")
    if new_txt:
        notes.append(f"[llm] 文本模型 {llm['model']} 已不在可用列表，自动切换为 {new_txt}")
    vl_url = llm.get("vl_base_url") or llm["base_url"]
    vl_empty = not llm.get("vl_model")
    new_vl = pick("vl", llm.get("vl_model") or "", vl_url,
                  llm.get("vl_api_key") or llm.get("api_key") or "", backfill=vl_empty)
    if new_vl:
        notes.append((f"[llm] 视觉模型为空，{_host(vl_url)} 已上线视觉，自动填入 {new_vl}" if vl_empty
                      else f"[llm] 视觉模型 {llm['vl_model']} 已不在可用列表，自动切换为 {new_vl}"))
    if notes:
        # 检测快照跨越多次网络调用（/models 较慢时窗口更长），落盘不能整份覆写——
        # 走 edit() 持锁只重放目标字段，防覆盖窗口内扫码回调/设置页写入的其他配置
        changes = {}
        if new_txt:
            changes["model"] = new_txt
        if new_vl:
            changes["vl_model"] = new_vl
        with config.edit() as c2:
            c2.setdefault("llm", {}).update(changes)
    return notes


# 模型分组（设置页「模型列表」按钮）：名字含 vl/4v/vision 视为视觉；非对话类（向量/语音/绘图等）滤掉
_VL_PAT = re.compile(r"vl|4v|vision", re.I)
# 名字不带 vl/vision 字样但确为视觉的已知模型（deepseek-flash：DeepSeek 官方图像理解指南口径）
_VL_KNOWN = {"deepseek-flash"}
_NOISE_PAT = re.compile(r"embedding|embed|rerank|tts|asr|audio|speech|voice|paraformer|sambert"
                        r"|wanx|wan2|t2v|i2v|cogview|cogvideo|generation", re.I)


def list_models_grouped() -> dict:
    """经 /models 拉取可用模型并按 文本/视觉 分组：{"text":[...], "vision":[...], "error":"..."}。
    视觉配了独立 API 时两家列表合并去重；无法核对的一侧在 error 里说明。"""
    llm = config.load()["llm"]
    txt_ids = _list_models(llm["base_url"], llm.get("api_key") or "") if llm.get("api_key") else None
    vl_key = llm.get("vl_api_key") or llm.get("api_key") or ""
    vl_url = llm.get("vl_base_url")
    vl_ids = (_list_models(vl_url, vl_key) if vl_key else None) if vl_url else txt_ids
    text: list[str] = []
    vision: list[str] = []
    for mid in sorted({m for lst in (txt_ids, vl_ids) if lst for m in lst}):
        if not _NOISE_PAT.search(mid):
            (vision if (_VL_PAT.search(mid) or mid in _VL_KNOWN) else text).append(mid)
    if not llm.get("api_key") and not vl_key:
        return {"text": [], "vision": [], "error": "未配置 API Key"}
    errs = []
    fail = False
    if not llm.get("api_key"):   # 只配了视觉 Key：文本侧根本没发请求，是「未配置」而非「获取失败」
        errs.append("文本 API 未配置 Key")
    elif txt_ids is None:
        fail = True
        errs.append("文本 API 列表获取失败")
    if vl_url and vl_ids is None:   # 仅独立视觉 API 才单列其失败;共用时归并到文本 API
        fail = True
        errs.append("视觉独立 API 列表获取失败")
    return {"text": text, "vision": vision,
            "error": "；".join(errs) + ("（Key 无效或服务商不支持 /models）" if fail else "")}


def _json_payload(txt: str) -> dict:
    """LLM 文本 → JSON dict 的统一口径（_llm_json / parse_receipt 共用单源）：直接
    loads；失败再取首个 { 到末个 } 的切片——兼容 ```` ```json {...} ``` ```` 围栏与
    前后寒暄文本（不支持 response_format 的 OpenAI 兼容服务商，如部分本地模型网关）。
    两种途径都失败、或解析出的不是对象（模型回了裸数组/字符串），一律给 {}——此前数组原样
    返回，批处理里 .get 直接 AttributeError，把整个导入预览打成 500。"""
    txt = (txt or "").strip()
    try:
        out = json.loads(txt)
    except json.JSONDecodeError:
        s, e = txt.find("{"), txt.rfind("}")
        if not (s >= 0 and e > s):
            return {}
        try:
            out = json.loads(txt[s:e + 1])
        except json.JSONDecodeError:
            return {}
    return out if isinstance(out, dict) else {}

def _llm_json(client: OpenAI, prompt: str, system: str = "", timeout: float | None = None) -> dict:
    """LLM 文本 → JSON dict（失败抛异常，原因由调用方决定记日志/上报还是兜底）。
    timeout：单次请求超时，覆盖客户端默认（导入批处理按总时限剩余传入）。"""
    resp = client.chat.completions.create(
        model=config.load()["llm"]["model"],
        messages=([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}],
        temperature=0,
        response_format={"type": "json_object"},
        **({"timeout": timeout} if timeout else {}),
    )
    return _json_payload(resp.choices[0].message.content or "{}")

def _chat_json(client: OpenAI, prompt: str, system: str = "") -> dict | None:
    """单次 JSON 调用（记账解析 / 编辑回合）：失败（网络/Key/超时/非 JSON）返回 None 由上层
    兜底，但**原因记日志**——此前裸 except 静默吞掉，配置错误（模型不支持 JSON 模式、欠费）
    在日志里无迹可查。"""
    try:
        return _llm_json(client, prompt, system) or None
    except Exception as e:
        _log.warning(f"LLM 调用失败（已兜底）：{type(e).__name__}: {e}")
        return None


def _sse(obj: dict) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def sse_stream(events: Iterator[dict]) -> Iterator[str]:
    """结构化事件 → SSE 文本（HTTP 边界统一序列化；bot 通道直接消费事件流，不再二次解析）。"""
    for ev in events:
        yield _sse(ev)
    yield "data: [DONE]\n\n"


# 批并发数：批调用纯网络等待（GIL 释放），6 路把大账单兜底耗时除以~6；再高会撞限流
_BATCH_CONCURRENCY = 6


class _BudgetExceeded(TimeoutError):
    """导入 AI 兜底总时限已到（未发出请求）：原文即中文提示，不走 _zh_error 映射。"""


def _batch_llm(client: OpenAI, groups: list, row_fn, deadline: float, errors: list) -> Iterator[tuple]:
    """批处理脚手架（分类兜底/名称兜底共用）：groups=[(行列表, prompt_fn), ...]，各组 50 行/批
    → 拼 rows JSON（no=批内序号）→ **全部批次同一线程池并发** → 按提交序回放，逐行产出
    (行, 模型返回值)。prompt 提交前拼好（worker 只做网络调用，无共享写）。
    单批超时 = 截止剩余（deadline，time.monotonic 刻度）、不重试；单批失败（异常 / 非 JSON
    对象）丢该批不阻断，**中文原因记进 errors 并写日志**——导入页据此区分「AI 没认出来」与
    「AI 根本没跑成」。分块复用 import_common._chunks。"""
    batches = [(chunk, prompt_fn([{"no": j, **row_fn(p)} for j, p in enumerate(chunk)]))
               for pending, prompt_fn in groups for chunk in _chunks(pending, 50)]
    if not batches:
        return
    sec = config.load().get("llm", {})
    _log.info(f"AI 批：{sum(len(c) for c, _ in batches)} 行 / {len(batches)} 批 × {_BATCH_CONCURRENCY} 并发，"
              f"模型 {sec.get('model') or '?'} @ {_host(sec.get('base_url'))}，时限剩余 {deadline - time.monotonic():.0f}s")

    def call(prompt):
        left = deadline - time.monotonic()
        if left < 1:
            raise _BudgetExceeded(f"AI 兜底总时限 {_IMPORT_AI_BUDGET} 秒已到，余下未处理")
        return _llm_json(client, prompt, timeout=left)

    with ThreadPoolExecutor(max_workers=_BATCH_CONCURRENCY) as pool:
        futures = [(chunk, pool.submit(call, prompt)) for chunk, prompt in batches]
        for chunk, fut in futures:
            try:
                out = fut.result()
            except Exception as e:
                errors.append(str(e) if isinstance(e, _BudgetExceeded) else _zh_error(e))
                _log.warning(f"AI 批失败（{len(chunk)} 行丢弃，不阻断）：{type(e).__name__}: {e}")
                continue
            if not out:   # 模型答了但不是 JSON 对象（裸数组/寒暄文本）：同属失败，不当「拿不准」
                errors.append("模型返回内容无法解析（不是 JSON 对象），可在设置页换个模型试试")
                _log.warning(f"AI 批失败（{len(chunk)} 行丢弃）：模型返回非 JSON 对象")
                continue
            for j, p in enumerate(chunk):
                yield p, out.get(str(j))


# ---------- 自然语言记账 ----------

# 就倾向选 transfer → 变成不计收支，与导入侧口径不一致（见 platform_templates.WX_TRANSFER_TYPES）
_TYPE_RULE = (
    "type 判断规则（重要）：转给别人、给别人发红包算 expense（如「给大宝转了100」「给小李发红包50」）；"
    "别人转给我、收到转账/红包算 income（如「小明给我转了50」「收到小王转账」）；"
    "只有自有账户之间搬钱才用 transfer（还信用卡、买理财/余额宝、给零钱充值、零钱提现），"
    "这类没有真实收支发生。"
    "「退款/退回的钱」（如「微信退款到账50」）不算 income——type 填 transfer（不计收支），"
    "note 注明退款事由，用户可在流水编辑里关联原消费冲减支出（与账单导入侧「退款不计收入」同口径）。"
)

_AMOUNT_DATE_RULE = (
    "金额与日期规则：金额词形不限「花了/去了/买了/随了/付了/消费了」等，句中任何紧跟数字的消费金额都填进 amount，"
    "数字后可省略「块/元」（「买了52零食」amount=52、name=零食）；「万」要换算（「随了1万5礼金」amount=15000）。"
    "日期：相对词（昨天/前天/上周五）按今天换算；「10月3号」这类缺年份的默认今年，"
    "若换算出的日期在今天之后则取去年（记的都是已发生的事）；带「上个月/去年」的按之换算。"
    "句首的日期/时间适用于句中所有笔（「昨天买早餐5块 午饭15」两笔都是昨天）。"
    "带时段词时 date 输出 YYYY-MM-DD HH:MM，映射：早上→08:00、上午→09:00、中午/午饭/午餐→12:00、"
    "下午→14:00、晚上→18:00（「10月3号中午吃了15」date=当年10月3日 12:00）；无时段词只给日期。"
)

# 账户选择规则（BOOKING_SYSTEM / CHAT_TOOLS / 对话 system 三处共用，单源防口径漂移）
_ACCOUNT_RULE = "用户说微信/支付宝/刷卡等支付方式时选对应账户，解析不到留空"

# 礼金/份子钱规则（记账解析与对话工具共用）：name 必须是人名，note 是喜事对象和事由
_GIFT_RULE = (
    "礼金/份子钱场景（无论收出）name 填对方的人名或称呼，note 填喜事对象和事由，"
    "人名+结婚/满月/白事+金额即是礼金场景，句中没出现「人情/份子钱」字样也一样；"
    "不要在 name 里填礼金/份子钱这类泛化词，也不要把整句塞进 note："
    "「10月3号小明儿子结婚去了5000」→ expense、5000、name=小明、note=儿子结婚；"
    "「收到小李结婚礼金600」→ income、600、name=小李、note=结婚礼金。"
)

# 条目字段说明单源（BOOKING_SYSTEM 与 EDIT_ROUND_SYSTEM 共用；CHAT_TOOLS 是 JSON Schema
# 结构化格式，字段语义与此保持一致但形式不同）——改字段只动这里，防三处提示词漂移
_ITEM_FIELDS_SPEC = (
    'type(expense/income/transfer)、amount(数字,元)、'
    'category_name(分类名,必填:从可用分类清单里选一个,没有合适的支出选「其他」、'
    '收入选「其他收入」)、'
    'account(账户名,从可用账户清单里选;' + _ACCOUNT_RULE + ')、'
    'date(YYYY-MM-DD,相对词如昨天要换算)、'
    'name(简短品项名,必填:早餐/午餐/打车/加油/工资这类词)、'
    'note(补充信息,可空:商家/门店/地点/事由)。'
)

# 常用场景速查（分类按场景词就近归类；与离线兜底词典口径一致——没场景的生鲜食材
# 归日用百货、现成吃食归餐饮美食。模型另有可用分类清单+近 50 条少样本，此处只给
# 高频口语场景，避免清单外自由发挥）
_CATEGORY_RULE = (
    "分类按场景选：早饭/午饭/晚饭/外卖/奶茶/小吃/夜宵/豆浆→餐饮美食；"
    "超市/买菜/鱼/肉/蔬菜/水果等生鲜食材→日用百货；"
    "打车/地铁/公交/火车/机票→交通出行；加油/充电→加油充电；洗车/保养/修车/停车→爱车养车；"
    "话费/水电燃气/宽带→充值缴费；房租/物业费/房贷→住房物业；"
    "看病/住院/药店/感冒药/买药→医疗健康；电影/游戏/旅游/健身/唱歌/打球/视频会员→文化休闲；"
    "衣服/鞋/包→服饰装扮；理发/剪头发/化妆品→美容美发；手机/电脑/家电→数码电器；"
    "课程/培训/书本→教育培训；奶粉/尿裤/玩具→母婴亲子；替家人垫付→亲友代付；"
    "工资/奖金/年终奖/加班费→工资薪酬；兼职/外快→兼职副业；理财/利息/分红→理财收益；报销→报销。"
    "句中没场景时：生鲜食材默认日用百货，现成吃食默认餐饮美食，药品进医疗健康。"
)

BOOKING_SYSTEM = (
    "你是记账解析器。把用户的一句话解析成 JSON。一句话里可能有多笔（「早上过早5块 中午吃饭20块」是两笔），"
    "必须逐笔拆分；只有一笔也放进 items 数组。只输出 JSON。输出格式："
    '{"items":[{...}]}，每个 item 字段：'
    + _ITEM_FIELDS_SPEC
    + "例：「早上在肯德基吃了5块钱的早餐」→ name=早餐、note=肯德基；"
    "「早上吃了5块钱的早饭」→ name=早餐、note=空；"
    "「10月发工资8500」→ type=income、name=工资。"
    + _GIFT_RULE
    + _CATEGORY_RULE
    + _AMOUNT_DATE_RULE + _TYPE_RULE
)


def _top_cat_names(ledger_id: int) -> str:
    """账本一级分类清单串（顿号连接）——提示词「可用分类」单源：文字记账与小票识别共用。"""
    return "、".join(r["name"] for r in dbm.connect().execute(
        "SELECT name FROM categories WHERE ledger_id=? AND parent_id IS NULL", (ledger_id,)))


def _booking_context(ledger_id: int) -> tuple[str, str, str]:
    """记账上下文：一级分类清单 + 可用账户清单 + 最近 50 条备注→分类少样本（parse_booking 与 chat 共用）。"""
    conn = dbm.connect()
    samples = conn.execute(
        "SELECT note, c.name FROM transactions t LEFT JOIN categories c ON t.category_id=c.id "
        "WHERE t.ledger_id=? AND t.note != '' ORDER BY t.id DESC LIMIT 50", (ledger_id,)).fetchall()
    few = chr(10).join(f"{s['note']}→{s['name']}" for s in samples if s["name"])
    accs = conn.execute(
        "SELECT name FROM accounts WHERE ledger_id=? ORDER BY sort, id", (ledger_id,)).fetchall()
    return (_top_cat_names(ledger_id), "、".join(a["name"] for a in accs), few)


def _ledger_users(conn, ledger_id: int) -> list[str]:
    """账本里的全部用户（attribution_groups，按排序顺序）。"""
    return [r["name"] for r in conn.execute(
        "SELECT name FROM attribution_groups WHERE ledger_id=? ORDER BY sort, id", (ledger_id,))]


def _member_roster(conn, ledger_id: int) -> str:
    """成员（用户）清单，与统计页归属口径一致：用户=attribution_groups（顶栏记账人，
    手动/AI 记账默认归属其名，不经 attributions 行——只查 attributions 会漏掉纯手动账本
    的全部用户）；未归入用户的原始归属（平台导入产生）单列。用户在前，去重保序。"""
    names = _ledger_users(conn, ledger_id) + [r["name"] for r in conn.execute(
        "SELECT name FROM attributions WHERE ledger_id=? AND group_id IS NULL ORDER BY id",
        (ledger_id,))]
    return "、".join(dict.fromkeys(names))   # 去重保序


def _account_id_by_name(rows, name) -> int | None:
    """账户名 → id（在已取好的账户行上解析）：先精确，再包含匹配（说「微信」→ 账户「微信支付」）。
    解析不到返回 None（前端草稿卡回落未指定/默认现金）。"""
    if not name or not str(name).strip():
        return None
    name = str(name).strip()
    for r in rows:
        if r["name"] == name:
            return r["id"]
    for r in rows:
        if name in r["name"] or r["name"] in name:
            return r["id"]
    return None

def _resolve_account(ledger_id: int, name) -> int | None:
    """单次调用的账户解析（bot 改单等低频路径）；多笔循环（_booking_items）先取一次
    账户表再逐条调 _account_id_by_name，避免每条草稿重复全表查询。"""
    rows = dbm.account_rows(dbm.connect(), ledger_id)
    return _account_id_by_name(rows, name)


#   收侧(收了/收到/到账/进账/报销)一律收入;
#   发侧(发了/发工资)为收入,但「发红包」是给别人发 → 支出
#   「退款」不在收入动词里：退款不是收入（会虚增收入统计），应走 transfer 不计收支
#   并在流水里关联原消费冲减（与 _TYPE_RULE / 导入侧口径一致）
_CUE_IN = ("收了", "收到", "到账", "进账", "报销")
_CUE_FA = ("发了", "发工资")


def _income_fix(text: str, items: list):
    """收支方向收口：
    单笔 + 原句含收入动词（发了/发工资/收到/收了/到账/进账）→ income;
    「发红包」例外（给别人发=支出，与 _TYPE_RULE 同口径）；
    「退款」句子豁免——退款不是收入（虚增收入统计），保持模型判定（规则已引导 transfer）。
    多笔句不收口，防误伤。"""
    if len(items) != 1:
        return
    it = items[0]
    if (it.get("type") != "expense"
            or "退款" in text
            or not any(c in text for c in _CUE_IN + _CUE_FA)
            or ("红包" in text and "收到" not in text and "收了" not in text)):
        return
    it["type"] = "income"


# 喜事短语：可选辈分 + 场合词；人名取其前紧邻的 1-4 个汉字（去掉号/日/月/年等日期残字）
_OCCASION_RE = re.compile(
    r"(?:儿子|女儿|孙子|孙女|外孙(?:子|女)?)?(?:结婚|大婚|办?婚礼|出嫁|嫁女|千金|满月|百日宴?|丧事|白事|办?葬礼|乔迁|升学宴?|生日)")
_DATE_TAIL = "0123456789号日月年点时分周晚"
# 「参加了同学婚礼宴席AA制200」「给儿子买了结婚对戒8000」这类正常消费会被旁路误伤；
# 真实礼金句（无论收出）实测都自带指示词，旁路并无必要。
_GIFT_HINTS = ("人情", "礼金", "份子", "随了", "上了", "去了", "封了", "包了", "给了", "送了", "贺了")

_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "两": 2}
_PERIOD_HM = [("早上", "08:00"), ("早晨", "08:00"), ("清晨", "07:00"), ("上午", "09:00"),
              ("中午", "12:00"), ("午饭", "12:00"), ("午餐", "12:00"), ("午后", "13:00"),
              ("下午", "14:00"), ("傍晚", "17:00"), ("晚上", "18:00"), ("晚饭", "18:00"),
              ("晚餐", "18:00"), ("夜宵", "22:00"), ("半夜", "23:00"), ("深夜", "23:00")]
_TIME_RE = re.compile(r"(?:(\d{1,2})[点:：时]|([一二三四五六七八九十两]{1,3})[点时])(?:(\d{1,2})分?)?")


def _hour_minute(text: str) -> str | None:
    """句中显式时刻（8点/8:30/下午三点半）→ HH:MM；无显式时刻再看时段词。"""
    m = _TIME_RE.search(text)
    h = int(m.group(1)) if m and m.group(1) else None
    # PM 判定单点：显式 PM 词，或「中午」+ 小时刻（中午1点=13点；中午11点临近正午
    # 保持 11 点不进位——全量进位会成 23 点，故窗口限 1-2 点）
    pm = (any(w in text for w in ("下午", "午后", "傍晚", "晚上", "晚饭", "晚餐", "夜宵", "半夜", "深夜"))
          or ("中午" in text and h is not None and 1 <= h <= 2))
    if m:
        if h is None:
            cn = m.group(2)
            if len(cn) == 1:
                h = _CN_NUM.get(cn, 0)
            elif cn[0] == "十":            # 十二 → 12
                h = 10 + _CN_NUM.get(cn[1], 0)
            elif cn[-1] == "十":           # 二十 → 20（原式 2*10+10=30 越界被丢，整族解析失败）
                h = _CN_NUM.get(cn[0], 0) * 10
            else:                          # 二十三 → 23
                h = _CN_NUM.get(cn[0], 0) * 10 + _CN_NUM.get(cn[-1], 0)
        if 1 <= h <= 12 and pm and h < 12:
            h += 12
        mm = int(m.group(3)) if m.group(3) else (30 if text[m.end():m.end() + 1] == "半" else 0)
        return f"{h:02d}:{mm:02d}" if 0 <= h <= 23 and mm < 60 else None
    for w, hm in _PERIOD_HM:
        if w in text:
            return hm
    return None


def _gift_fix(text: str, it: dict):
    """礼金场景字段收口：name 必须是对方人名/称呼，note 是喜事短语。命中即以规则为准（LLM 极易给泛化名）。
    门槛：句中有礼金指示词（去了/上了/随了/礼金…）。「参加婚礼宴席AA制」「给儿子买结婚对戒」
    这类正常消费没有指示词，不进礼金分支。"""
    m = _OCCASION_RE.search(text)
    if not m or not any(h in text for h in _GIFT_HINTS):
        return
    person = re.search(r"[\u4e00-\u9fa5]{1,4}$", text[:m.start()])
    name = person.group(0).lstrip(_DATE_TAIL) if person else ""
    name = re.sub(r"^(收到|收了|给了|回了|恭喜|恭贺|给|送)", "", name)
    if not name or name == "我" or name == m.group(0):
        return
    it["name"] = name
    it["note"] = m.group(0)


def _time_fix(text: str, it: dict):
    """10 位日期 + 句中时段/时刻 → 补 HH:MM（LLM 已带时刻则不动）。"""
    d = str(it.get("date") or "")
    if len(d) == 10:
        hm = _hour_minute(text)
        if hm:
            it["date"] = f"{d} {hm}"


# 收入侧专属一级分类（红包礼金/人情往来两侧同名，不在内）：判出这些说明说话人
# 意图是收入——解析没看到收入动词按支出算的要翻转回来，两侧同名的交给原判定
_INCOME_ONLY = tuple(set(dbm.INCOME_CATEGORIES) - set(dbm.EXPENSE_CATEGORIES))


def _kw_fallback_category(it: dict, lexicon_first: bool = False) -> None:
    """条目没有可用分类名时用关键词补位（离线正则兜底 / LLM 漏给分类或只给了「其他」共用）：
    词典先行（TOP_KEYWORD_LEXICON 与账单导入同源），随后三条口语规则补语境，均只对支出生效：
    ① 就餐动词：「吃/喝」开头是就餐——食材判日用/判不到的都进餐饮（吃鱼/喝汤），
      药/保健/补品类进医疗（吃药不进餐饮）；
    ② 苹果/小米歧义：词典不收裸词，小额按食材、大额（≥500 元）按手机型号；
    ③ 收入翻转：判出收入专属分类（年终奖/兼职/理财…）→ 翻成收入，不留
      「支出条目挂收入分类」的空标签。
    「没有可用分类名」有三种：没给；只给了「其他/其他收入」（没选时的落点，视同没给——用户定的
    口径，导入的 AI 兜底同此）；图片记账（lexicon_first=True）给的任何分类——词典认出的分类优先于它，
    和账单导入同一顺序：停车归爱车养车、五金归日用百货这类约定，只拿到分类名的视觉模型不知道
    （真机上它把停车费归了加油充电、五金归了其他）。
    条目原本带着分类名（哪怕是落点）时，模型已经看清了收支方向：词典没认出、或认出的是收入类而
    这一行是支出（如「利息」），都不动它，也不翻转；口语规则②③因此只在原本没有分类名时生效。"""
    given = str(it.get("category_name") or "")
    is_exp = it.get("type", "expense") == "expense"
    if given and given != dbm.FALLBACK_TOP["expense" if is_exp else "income"] and not lexicon_first:
        return
    import import_bill as ib
    name = str(it.get("name") or "")
    kw = ib._top_by_keyword(f"{name} {it.get('note','')}", it.get("amount"))
    if given and (kw is None or is_exp and kw in _INCOME_ONLY):
        return
    if is_exp and name[:1] in ("吃", "喝"):
        if any(w in name for w in ("药", "保健", "补", "钙", "维")):
            kw = "医疗健康"
        elif kw == "日用百货" or kw is None:
            kw = "餐饮美食"
    if is_exp and kw is None and ("苹果" in name or "小米" in name):
        kw = "数码电器" if (it.get("amount") or 0) >= 50000 else "日用百货"
    if kw:
        if is_exp and kw in _INCOME_ONLY:
            it["type"] = "income"
        it["category_name"] = kw

def _cat_ids(ledger_id: int | None, items: list, cat_rows=None) -> None:
    """就地注记 category_id（db.match_top_cat 唯一匹配实现，空名不中由它守）：
    _booking_items（LLM/编辑回合）、fix_local 兜底、parse_receipt、bot 入库共用。
    此前 App 前端 ai.js 另抄一份同规则匹配，漂移即静默分错类；现 API 一律带 id
    下发，JS 副本已删。解析不到留 None（卡片回落未分类）。"""
    if not (ledger_id and items):
        return
    rows = cat_rows if cat_rows is not None else dbm.top_cat_rows(dbm.connect(), ledger_id)
    for it in items:
        ttype = it.get("type") if it.get("type") in dbm.TX_TYPES else "expense"
        hit = dbm.match_top_cat(rows, str(it.get("category_name") or "").strip(), ttype)
        it["category_id"] = hit["id"] if hit else None


def _booking_items(raw_items, ledger_id: int | None = None, text: str = "") -> list:
    """条目草稿规范化：只保留有金额的 dict，元换算成分（与前端 amount 单位一致）；
    account 账户名解析成 account_id，解析不到留 None；传入原句做礼金人名/时段时刻的规则化收口。"""
    items = [it for it in (raw_items or []) if isinstance(it, dict) and it.get("amount") is not None]
    # 账户/分类表各取一次供逐条解析（旧版每条草稿 1-2 次全表查询，多笔句 50 条=100 次同查询）
    conn = dbm.connect() if ledger_id else None
    acc_rows = dbm.account_rows(conn, ledger_id) if conn else []
    cat_rows = dbm.top_cat_rows(conn, ledger_id) if conn else []
    for it in items:   # 元 → 分（口说金额经 cents_loose 单点："5000元"/"1.5万" 都认）
        # inf/nan/溢出在换算单点收口（此前 round(nan*100) 不抛异常，nan 直接下发
        # 非法 JSON 炸前端）；None=解析不了 → 置 0 交由前端 filter/确认闸拦截
        it["amount"] = cents_loose(it["amount"]) or 0
        it["account_id"] = _account_id_by_name(acc_rows, it.get("account"))
        # 未提账户 → 默认「现金」（建账种子账户，被删/改名则不硬填）。
        # 提了账户但解析不到的**不**硬填：「用银行卡付」没有对应账户时填现金反而是错，
        # 留给用户在草稿/编辑里补——微信 bot 直连无编辑界面，靠确认后的待确认/编辑弹窗兜底。
        if acc_rows and it["account_id"] is None and not str(it.get("account") or "").strip():
            it["account_id"] = _account_id_by_name(acc_rows, "现金")
        # 礼金收口仅限单笔句：_gift_fix 按整句判定，多笔句（「小明儿子结婚随了500 午饭15」）
        # 会把其他笔也改写成人名/事由（与 _income_fix 的多笔守卫同口径）
        if len(items) == 1:
            _gift_fix(text, it)
        # 日期：宽松写法归一 ISO（_time_fix 按 10 位判定，卡片日期框只认 ISO）；认不出/缺省
        # 按今天——与 App 卡片、bot 确认入库的兜底同口径，同日重复提示（dup_hints）才对得上
        it["date"] = dbm.iso_date_ok(str(it.get("date") or "")) or datetime.date.today().isoformat()
        # 时段补时刻同为整句启发式（取句中首个时刻），与 _gift_fix 一样只对单笔句成立——
        # 多笔句「早上8点早餐5块 中午午饭20」会把午饭也补成 08:00；多笔各自时刻由 LLM 给
        if len(items) == 1:
            _time_fix(text, it)
        _kw_fallback_category(it)
    if items:
        _income_fix(text, items)
    # 分类 id 注记放 _income_fix 之后：收支方向收口可能换 type，两段式匹配按 type 过滤
    _cat_ids(ledger_id, items, cat_rows)
    _dup_hints_safe(ledger_id, items)
    return items


def _dup_hints_safe(ledger_id: int | None, items: list) -> None:
    """同日同额重复提示（容错单点）：查询失败只跳过提示、不弃条目——LLM 记账、
    兜底记账、导入预览三路同口径（此前一份裸跑失败弃整张草稿、一份吞掉，答案不一）。"""
    if not (items and ledger_id):
        return
    try:
        dbm.dup_hints(dbm.connect(), ledger_id, items)
    except Exception:
        _log.warning("重复提示查询失败（跳过，不影响记账）", exc_info=True)


def parse_booking(text: str, ledger_id: int, today: str) -> dict:
    """自然语言 → 结构化流水预览（6.3），支持一句话多笔；注入该账本最近 50 条备注→分类做少样本。"""
    client = _client()
    if not client:
        return {"error": _NO_KEY_HINT}
    cat_list, acc_list, few = _booking_context(ledger_id)
    nl = chr(10)
    prompt = ("今天是 " + today + "。可用分类：" + cat_list + "。可用账户：" + acc_list + "。" + nl
              + "用户历史记账习惯（备注→分类）：" + nl + few + nl + nl + "用户输入：" + text)
    out = _chat_json(client, prompt, BOOKING_SYSTEM)
    # 兼容两种返回：{"items":[...]}（标准）/ 单个对象（LLM 未按格式输出时的兜底）
    raw = out.get("items") if isinstance(out, dict) else None
    if not isinstance(raw, list) or not raw:
        raw = [out] if isinstance(out, dict) and "amount" in out else []
    items = _booking_items(raw, ledger_id, text)
    return {"items": items, "text": text} if items else {"error": "AI 解析失败，请稍后重试"}


def import_deadline() -> float:
    """导入预览 AI 兜底的截止时刻（time.monotonic 刻度）：分类兜底与名称兜底共用一个，
    整段在 _IMPORT_AI_BUDGET 内收尾。"""
    return time.monotonic() + _IMPORT_AI_BUDGET


def resolve_subcategories_batch(previews: list, ledger_id: int | None = None,
                                deadline: float | None = None) -> dict:
    """AI 兜底分类：对 classified_via=raw 且待确认的行，从一级分类清单里选（50 行/批，
    收支两组同池并发，截止见 import_deadline）。返回状态供导入页向用户说明 AI 做了什么：
    {state, pending, hit, unsure, failed, error?}——state：none（无需 AI）/ no_key /
    ok / partial（部分批失败或超时）/ error（全部失败）。
    AI 答兜底分类（其他/其他收入）= 它也拿不准：不算命中、行仍待确认——此前按已分类免确认
    入库，与「兜底其他须待确认」相悖（真机：转给个人 ¥6999 被静默记成「其他」）。"""
    t0 = time.monotonic()
    pending = [p for p in previews if not p.get("skip") and not p.get("duplicate")
               and p["type"] != "transfer" and p.get("classified_via") == "raw"
               and p.get("need_confirm")]
    if not pending:
        return {"state": "none", "pending": 0, "hit": 0}
    client = _client(max_retries=0)
    if not client:
        _log.info(f"AI 兜底·分类：未配置 API Key，{len(pending)} 行保持待确认")
        return {"state": "no_key", "pending": len(pending), "hit": 0}
    tops = {}
    if ledger_id:
        for c in dbm.top_cat_rows(dbm.connect(), ledger_id):
            tops[(c["type"], c["name"])] = c["id"]
    by_type: dict = {}
    for p in pending:
        by_type.setdefault(p["type"], []).append(p)
    names_of = {t: [n for (t2, n) in tops if t2 == t] for t in by_type}
    nl = chr(10)

    def prompt_for(ftype):
        names, type_cn = names_of[ftype], ("支出" if ftype == "expense" else "收入")
        return lambda rows: ("以下是记账软件的一级分类清单：" + nl + "、".join(names) + nl
                             + "请逐笔仔细阅读 name/merchant/note（含商户名、车牌号等线索），"
                             "为每笔" + type_cn + "流水选择最合适的一级分类（必须从上面列表选，"
                             "无合适选" + dbm.FALLBACK_TOP[ftype] + "）。"
                             "不要把非餐饮消费归入餐饮美食。" + nl
                             + "流水：" + json.dumps(rows, ensure_ascii=False) + nl
                             + '返回 JSON：{"0": "一级分类", ...}，'
                             + "键必须严格等于各行 no，不要遗漏或新增。")

    errors: list = []
    answered = hit = 0
    for p, item in _batch_llm(
            client, [(group, prompt_for(t)) for t, group in by_type.items()],
            lambda p: {"name": (p.get("name") or "")[:60], "merchant": (p.get("merchant") or "")[:20],
                       "note": (p.get("note") or "")[:30], "amount": p["amount"] / 100},
            deadline or import_deadline(), errors):
        answered += 1
        ftype, names = p["type"], names_of[p["type"]]
        # 契约只约定字符串形态（见 prompt 的 '返回 JSON：{"0": "一级分类", ...}'）；
        # str() 容忍模型回数字等杂值（转成字符串后不命中名单，整行跳过），不再
        # 特判 dict 形态——那份残留兼容对 int/list 值会 AttributeError 炸整个导入预览
        parent = str(item or "").strip()
        # names 为空（该类型无一级分类）必须整行跳过：`not names or` 会让 LLM 编造的
        # 任意分类名通过校验、以 need_confirm=0 + category_id=None 的姿态免确认入库。
        # 答兜底分类同样跳过：行保持规则层的「其他 + 待确认」原状
        if not (parent and parent in names) or parent == dbm.FALLBACK_TOP[ftype]:
            continue
        text = f"{p.get('name','')} {p.get('merchant','')} {p.get('note','')}"
        # 重切「红包礼金」（＜200 的红包/转账红包不应建议人情往来）
        if parent == "人情往来":
            split = "红包礼金" if dbm.is_small_generic_packet(text, p.get("amount")) else "人情往来"
            if split != parent and tops.get((ftype, split)):
                parent = split
        p["parent_category"] = parent
        cid = tops.get((ftype, parent))
        if cid:
            p["category_id"] = cid
        p["category_name"] = parent
        p["classified_via"] = "ai"
        # 与导入侧统一口径（renqing_need_confirm 收口）：人情往来直接入库，
        # 红包礼金带拼手气/群红包字样直接入库，其余小额红包仍待确认
        p["need_confirm"] = (parent == "红包礼金" and dbm.renqing_need_confirm(text))
        hit += 1
    failed = len(pending) - answered
    out = {"state": "ok" if not failed else ("error" if not answered else "partial"),
           "pending": len(pending), "hit": hit, "unsure": answered - hit, "failed": failed}
    if errors:
        out["error"] = errors[0]
    _log.info(f"AI 兜底·分类：{len(pending)} 行，归类 {hit}，拿不准 {answered - hit}"
              + (f"，未完成 {failed}（{errors[0]}）" if failed else "")
              + f"，耗时 {time.monotonic() - t0:.1f}s")
    return out


def _names_prompt(rows: list) -> str:
    """名称兜底的批提示词（resolve_names_batch 用）。"""
    nl = chr(10)
    return ("以下是微信账单里的红包/转账流水，「商品」列为空或 \"/\"、「微信红包」等泛化值，名称缺失。" + nl
            + "请根据「交易对方」「备注」「交易类型」推断这笔往来对应的名称，规则：" + nl
            + "1) 取对方的人名/昵称（如“张三”“老王”），去掉“转账”“红包”“微信红包”等类型词；" + nl
            + "2) 群红包可提取群名；3) 备注里写了事由/对象时以备注为准；" + nl
            + "4) 只有泛化词、确实判断不出对象时返回空字符串，不要编造。" + nl
            + "流水：" + json.dumps(rows, ensure_ascii=False) + nl
            + '返回 JSON：{"0": "名称", ...}，键必须严格等于各行 no，判断不出的填 ""。')


def resolve_names_batch(previews: list, deadline: float | None = None) -> int:
    """AI 名称兜底：微信红包/转账行的「商品」列写作 "/"、「微信红包」这类泛化值，
    规则层回填「交易对方」后仍无名称时，让 LLM 从交易类型/对方/备注里提取名称（50 行/批；
    与分类兜底共用导入截止时刻，超时/失败的批跳过并记日志）。"""
    import import_bill as ib
    t0 = time.monotonic()
    pending = [p for p in previews if not p.get("skip") and not p.get("duplicate")
               and p.get("platform") == "wechat" and ib.is_meaningless_name(p.get("name"))]
    if not pending:
        return 0
    client = _client(max_retries=0)
    if not client:
        return 0
    n = 0
    errors: list = []
    for p, item in _batch_llm(
            client, [(pending, _names_prompt)],
            lambda p: {"交易类型": (p.get("map_source") or "")[:20],
                       "交易对方": (p.get("merchant") or "")[:30], "备注": (p.get("note") or "")[:60],
                       "金额": p["amount"] / 100,
                       "收/支": "支出" if p["type"] == "expense" else ("收入" if p["type"] == "income" else "不计收支")},
            deadline or import_deadline(), errors):
        nm = str(item or "").strip().strip('"“”')
        if not nm or ib.is_meaningless_name(nm):
            continue
        p["name"] = nm[:40]
        n += 1
    _log.info(f"AI 兜底·名称：{len(pending)} 行命中 {n}" + (f"（部分失败：{errors[0]}）" if errors else "")
              + f"，耗时 {time.monotonic() - t0:.1f}s")
    return n


def _stream(client: OpenAI, messages: list, model: str) -> Iterator[str]:
    resp = client.chat.completions.create(model=model, messages=messages, stream=True)
    for chunk in resp:
        delta = chunk.choices[0].delta.content if chunk.choices else None
        if delta:
            yield delta


def monthly_analysis(ledger_id: int, month: str) -> Iterator[dict]:
    """月度洞察事件流（结构化 dict，sse_stream 序列化 / bot 直消费）：只发聚合统计（非逐条流水）。
    取数与推流同罩异常：统计查询在 try 内——磁盘 I/O/长锁异常也要走 error 事件，
    不再让 SSE 中途裸断流（无 error 无 [DONE]，前端只能显示连接中断）。"""
    client = _client()
    if not client:
        yield {"error": _NO_KEY_HINT}
        return
    try:
        conn = dbm.connect()
        summary = dbm.stats_summary(conn, ledger_id, month)
        cats = dbm.stats_category(conn, ledger_id, month)[:12]
        arows = dbm.attribution_rows(conn, ledger_id, *dbm.month_range(month))
        mem_txt = "；".join(f"{r['person']} {r['expense']/100:.2f}" for r in arows[:8] if r["expense"])
        stat_text = (
            f"{month} 汇总：毛支出 {summary['gross_expense']/100:.2f} 元，退款 {summary['refund_deduction']/100:.2f} 元，"
            f"净支出 {summary['net_expense']/100:.2f} 元，收入 {summary['income']/100:.2f} 元。\n"
            "分类净支出（Top12）：" + "；".join(f"{c['name']} {c['net']/100:.2f}" for c in cats)
            + (f"\n成员支出（Top8）：{mem_txt}" if mem_txt else ""))
        model = config.load()["llm"]["model"]
        for piece in _stream(client, [
            {"role": "system", "content": "你是个人财务分析师。基于给定统计数据输出简洁的月度分析：总体概况、"
                                          "Top 分类点评、成员支出点评（给了成员数据时）、异常点、下月节流建议。"
                                          "用中文，条理清晰，不超过 300 字。"},
            {"role": "user", "content": stat_text}], model):
            yield {"text": piece}
    except Exception as e:
        yield {"error": _zh_error(e)}


CHAT_TOOLS = [{
    "type": "function",
    "function": {
        "name": "query_stats",
        "description": "查询账本统计数据。支持：汇总(summary)、分类明细(category)、日历按日(calendar)、"
                       "成员归属(attribution，每人支出/收入+人数+人均+每人差额，问『几个人/每位成员/每人/人均/"
                       "平均/AA/谁花得最多/谁垫付』时用，旅行账单算 AA 必用)、按月趋势(trend，每月毛支出/收入/"
                       "净支出序列，问『趋势/每月花多少/最近几个月对比』)、人情往来(renqing，每人给出/收到/"
                       "未还差额，问『人情/随礼/谁没还礼』)、账户(account，每账户支出，问『每个账户/某账户"
                       "花了多少』，type=income 时为每账户收入）、预算(budget，月预算×月数折算+剩余+是否超支，问『预算/还剩多少/超支没』)。"
                       "range=month 按月（默认）、year 按年、all 账本全部历史、custom 自定义日期区间"
                       "（from/to 为起止日，含当天，用于『上周/本周/某几天/最近N天』等区间问题）。"
                       "用户问'总共/一共/全部/累计'时用 all，问'某年'时用 year。",
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["summary", "category", "calendar", "attribution",
                                                    "trend", "renqing", "account", "budget"]},
                "range": {"type": "string", "enum": ["month", "year", "all", "custom"], "description": "统计范围，默认 month"},
                "month": {"type": "string", "description": "YYYY-MM，range=month 时生效，默认当月"},
                "year": {"type": "string", "description": "YYYY，range=year 时生效，默认当年"},
                "from": {"type": "string", "description": "YYYY-MM-DD，range=custom 时生效，区间起始日（含）"},
                "to": {"type": "string", "description": "YYYY-MM-DD，range=custom 时生效，区间结束日（含）"},
                "type": {"type": "string", "enum": ["expense", "income"], "description": "支出/收入侧，默认 expense；问收入/赚了/收了多少钱时必须用 income"},
                "category": {"type": "string", "description": "用户问到的分类名（如『餐饮』），有则必填：用于定位该分类的数据"},
            },
            "required": ["kind"],
        },
    },
}, {
    "type": "function",
    "function": {
        "name": "create_transactions",
        "description": "用户描述已经发生的消费/收入/转账（记账意图）时调用：把这句话整理成待确认的记账条目草稿。"
                       "只产生草稿，确认由用户在前端卡片上完成，不要声称已经记好账，也不要再输出记账结果文字。",
        "parameters": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "description": "一句话里的多笔必须逐笔拆分；只有一笔也要放进数组",
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string", "enum": ["expense", "income", "transfer"]},
                            "amount": {"type": "number", "description": "金额，单位元"},
                            "category_name": {"type": "string", "description": "分类名，必填，从可用分类里选；买菜/食材归日用百货，就餐归餐饮美食；没有合适的支出选「其他」、收入选「其他收入」"},
                            "account": {"type": "string", "description": "账户名，从可用账户清单里选（" + _ACCOUNT_RULE + "）"},
                            "date": {"type": "string", "description": "YYYY-MM-DD，相对词如昨天要换算"},
                            "name": {"type": "string", "description": "简短品项名，必填，如早餐/打车/加油（「在肯德基吃早餐」name=早餐）"},
                            "note": {"type": "string", "description": "补充信息可空：商家/门店/地点（「在肯德基吃早餐」note=肯德基）"},
                        },
                        "required": ["amount", "name"],
                    },
                },
            },
            "required": ["items"],
        },
    },
}]


def _y(v: int) -> float:
    """分值金额 → 元（保留两位）。"""
    return round(v / 100, 2)


def _attach(label: str, dfrom: str, dto: str, ft: str, cats: list, **extra) -> dict:
    """查账图表附件（前端 aiStatsCard 的契约：环形图 + 下钻键）；cats 喂分值，前端 /100。
    extra 携带维度标记（attribution/account=True 时前端换成成员/账户占比并禁用分类下钻）。"""
    return {"label": label, "from": dfrom, "to": dto, "flow": ft,
            "categories": cats, **extra}


# 查账工具结果里的金额键（分→元转 _y 只作用于这些键）：键名白名单收口代替
# 「见整数就 /100」的递归猜测——后者把分类 id、cnt、percent 一并卷进来，调用方曾
# 三处各自绕行（剔除 id、percent 用 float、金额显式 _y 不走递归）。
# 新工具结果新增金额字段时在这里登记。
_MONEY_KEYS = frozenset((
    "income", "expense", "gross", "gross_expense", "net", "net_expense",
    "spend", "refund", "refund_deduction", "given", "received", "balance",
    "total", "average", "diff", "amount",
    "budget_monthly", "budget_total", "remaining",
))

def _yuan(obj, money: bool = False):
    """把工具结果里的分值金额统一转成元，避免模型把分当元。
    money 标志沿结构传播：dict 的键在 _MONEY_KEYS 内，其值（含嵌套列表）按分值转元；
    其余键（id/cnt/percent 等非金额整数）原样通过。"""
    if isinstance(obj, dict):
        return {k: _yuan(v, money or k in _MONEY_KEYS) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_yuan(x, money) for x in obj]
    if money and isinstance(obj, int) and not isinstance(obj, bool):
        return _y(obj)
    return obj


def _settlement_plan(names: list, diffs: list) -> list:
    """AA 最少转账结算方案（经典贪心：最大应收↔最大应付配对），全程分值整数运算。
    前置条件：diffs 收支守恒（_attribution_tool 已把人均取整残差归一到支出最大者）。
    模型自行心算「谁给谁多少」易错（真机踩过：欠 273.75 给出 335 的方案），
    结算方案一律以此结果为准。"""
    creds = sorted(([n, d] for n, d in zip(names, diffs) if d > 0), key=lambda x: -x[1])
    debts = sorted(([n, -d] for n, d in zip(names, diffs) if d < 0), key=lambda x: -x[1])
    plan, i, j = [], 0, 0
    while i < len(creds) and j < len(debts):
        t = min(creds[i][1], debts[j][1])
        plan.append({"from": debts[j][0], "to": creds[i][0], "amount": t})
        creds[i][1] -= t
        debts[j][1] -= t
        if not creds[i][1]:
            i += 1
        if not debts[j][1]:
            j += 1
    return plan


def _attribution_tool(conn, ledger_id: int, dfrom: str, dto: str,
                      label: str, ft: str, ret) -> tuple[str, dict | None]:
    """成员归属统计（人均/AA 场景）。账本里的全部用户（attribution_groups）默认都参与分摊，
    区间内没记账的按 0 补齐。人均/差额在分值上取整运算（避免浮点漂移），全程分值进结果，
    转元统一交 ret() 的 _yuan 键名白名单——cnt/member_count 等计数字段不误伤。"""
    rows = dbm.attribution_rows(conn, ledger_id, dfrom, dto)
    side = "income" if ft == "income" else "expense"
    members = [{"name": r["person"], "cnt": r["cnt"], "expense": r["expense"], "income": r["income"],
                **({"group_members": [m["person"] for m in r["members"]]} if r["group"] else {})}
               for r in rows]
    seen = {m["name"] for m in members}
    members += [{"name": nm, "cnt": 0, "expense": 0, "income": 0}
                for nm in _ledger_users(conn, ledger_id) if nm not in seen]
    vals = [m[side] for m in members]
    total, n = sum(vals), len(members)
    avg = round(total / n) if n else 0
    diffs = [v - avg for v in vals]
    rem = sum(diffs)
    if rem:
        # 人均取整残差（<n/2 分）记到支出最大者头上，diffs 恰好守恒——结算方案收支才能闭合
        diffs[vals.index(max(vals))] -= rem
    for m, d in zip(members, diffs):
        m["diff"] = d          # 该成员-人均：正=多垫付（应收），负=少付（应补）
    result = {"label": label, "type": ft, "member_count": n, "total": total,
              "average": avg,
              "note": "金额单位元；members 已包含账本里的全部用户（区间内没记账的为 0 元）；"
                      "average=总额÷members 人数；diff=该成员-人均，"
                      "正数多垫付应收、负数少付应补；settlement=算好的最少转账结算方案"
                      "（谁给谁多少，收支已守恒），问 AA/结算时直接引用、不要自行计算",
              "members": members,
              "settlement": _settlement_plan([m["name"] for m in members], diffs)}
    attach = _attach(label, dfrom, dto, ft,
                     [{"name": m["name"], "net": v} for m, v in zip(members, vals) if v > 0],
                     attribution=True)
    return ret(result), attach


def _budget_tool(conn, ledger_id: int, rng: str,
                 dfrom: str, dto: str, label: str) -> dict:
    """预算进度：ledgers.budget 为月预算（分），区间预算=月预算×月数（与账户页折算一致），
    range=all 不折算只报净支出。percent 是进度百分比（0-100），非分值，不在金额白名单。"""
    budget = conn.execute("SELECT budget FROM ledgers WHERE id=?",
                          (ledger_id,)).fetchone()["budget"]
    spend = dbm.stats_summary_range(conn, ledger_id, dfrom, dto)["net_expense"]
    months = {"month": 1, "year": 12, "all": 0}.get(rng)
    if months is None:   # custom：按区间覆盖的自然月数（db.range_months 单源，与账户页共用）
        months = dbm.range_months(dfrom, dto)
    out = {"label": label, "spend": spend, "budget_monthly": budget}
    if not budget:
        out["note"] = "未设置月预算（在应用的「账户」页设置）；spend 为该区间净支出"
        return out
    if months:
        total = budget * months   # budget/months 均非零（上方已挡），total 恒正
        out.update(budget_total=total, remaining=total - spend,
                   percent=float(round(spend * 100 / total)),
                   note="budget_monthly=月预算，budget_total=月预算×月数；remaining<0 即超支")
    else:
        out["note"] = "「全部」范围不按预算折算（与账户页一致），仅报区间净支出"
    return out


def _resolve_range(rng: str, month: str, args: dict) -> tuple[str, str, str]:
    """问句区间 → (dfrom, dto 排他上界, label)：all=全域哨兵 / year=年（脏年份回落今年）/
    custom=[from,to] 闭区间经 incl_to_excl 翻译 / 其余=month 整月。"""
    if rng == "all":
        return "2000-01-01", "2100-01-01", "全部"
    if rng == "year":
        year = args.get("year") or datetime.date.today().strftime("%Y")
        try:
            yfrom, yto = dbm.year_range(str(year))
        except ValueError:
            # 模型给两位/脏年份：回落今年（格式裁判单源在 db.year_range，与 /api/stats/monthly 同口径），
            # 免得 "26-01-01" 这类区间进 date 字典序比较产出不可预期的统计
            year = datetime.date.today().strftime("%Y")
            yfrom, yto = dbm.year_range(year)
        return yfrom, yto, f"{year}年"
    if rng == "custom":
        # 端点先过 iso_date_ok（格式裁判单源）：认不出的（模型幻觉「上周」等）当缺省——
        # 此前直接进 incl_to_excl 的 strptime 抛 ValueError，整轮变英文报错
        cf = (dbm.iso_date_ok(str(args.get("from") or "")) or "")[:10]
        ct = (dbm.iso_date_ok(str(args.get("to") or "")) or "")[:10]
        today = datetime.date.today().strftime("%Y-%m-%d")
        if not cf:
            cf = ct or today
        if not ct:
            ct = cf
        # [from, to] 闭区间 → 后端统计按 date < 排他上界（换算走 db.incl_to_excl 单点）
        return cf, dbm.incl_to_excl(ct), (f"{cf} ~ {ct}" if cf != ct else cf)
    try:
        dfrom, dto = dbm.month_range(month)
    except ValueError:
        # 脏月份（「上个月」等）同 year 分支回落本月，不抛成整轮英文报错
        month = datetime.date.today().strftime("%Y-%m")
        dfrom, dto = dbm.month_range(month)
    return dfrom, dto, month

def _account_tool(conn, ledger_id: int, dfrom: str, dto: str, ft: str, label: str, ret):
    """kind=account：每账户收入 / 净支出（毛−退款，与统计页账户列表同口径）+ 条形图附件。"""
    names = {r["id"]: r["name"] for r in dbm.account_rows(conn, ledger_id)}
    if ft == "income":
        vals = dbm.account_income_map(conn, ledger_id, dfrom, dto)
    else:
        vals = {a: g - rf
                for a, (g, rf) in dbm.account_spend_map(conn, ledger_id, dfrom, dto).items()}
    key = "income" if ft == "income" else "spend"
    accs = [{"name": names.get(a, "未指定"), key: v} for a, v in vals.items()]
    accs += [{"name": nm, key: 0} for aid, nm in names.items() if aid not in vals]   # 区间零支出的账户也列出
    accs.sort(key=lambda x: -x[key])
    attach = _attach(label, dfrom, dto, ft,
                     [{"name": a["name"], "net": a[key]} for a in accs if a[key] > 0],
                     account=True)
    return ret(accs), attach

def _run_tool(ledger_id: int, args: dict) -> tuple[str, dict | None]:
    """执行 query_stats。返回 (给模型看的 JSON 结果, 给前端渲染的图表附件或 None)。"""
    conn = dbm.connect()
    def ret(data):
        return json.dumps(_yuan(data), ensure_ascii=False)
    kind = args["kind"]
    # 人情缺省全量（与统计页 /api/stats/renqing 同口径：人名的往来是历史概念）——
    # 模型忘传 range=all 时按当月取会漏旧账，缺省在后端兜住
    rng = args.get("range") or ("all" if kind == "renqing" else "month")
    month = args.get("month") or datetime.date.today().strftime("%Y-%m")
    dfrom, dto, label = _resolve_range(rng, month, args)
    ft = args.get("type") or "expense"   # 支出/收入侧（问收入必须传 income）
    if kind == "attribution":
        return _attribution_tool(conn, ledger_id, dfrom, dto, label, ft, ret)
    if kind == "trend":
        # 按月趋势序列（每月毛支出/收入/净支出），文字回答即可，无图表附件
        return ret(dbm.stats_trend(conn, ledger_id, dfrom, dto)), None
    if kind == "renqing":
        # 人情按问句区间取数（range=all 即全量）；结果包一层 note 说明 balance 方向——
        # 方向解释只在这里存在一份，模型照念即可（真机踩过：没 note 时模型猜反差额含义）
        rows = dbm.stats_renqing(conn, ledger_id, dfrom, dto)
        return ret({"note": "given=我随出（支出）、received=我收到（收入）、"
                            "balance=given-received：正数=我多给、对方尚未还礼；"
                            "负数=我收得多、我尚未回礼（我欠对方），按此解释引用，不要自行推断方向",
                    "persons": rows}), None
    if kind == "account":
        return _account_tool(conn, ledger_id, dfrom, dto, ft, label, ret)
    if kind == "budget":
        return ret(_budget_tool(conn, ledger_id, rng, dfrom, dto, label)), None
    # 附件图表数据：任何查账调用都附——该区间的一级分类净额环形图（stats_category_range 已按净额降序）
    # 统计一律走 *_range 变体：dfrom/dto 已由 _resolve_range 解析（含脏月份回落本月），
    # 不再透传原始 month——那会让 _resolve_range 刚消过毒的值在下游再炸一遍 ValueError
    cats = dbm.stats_category_range(conn, ledger_id, dfrom, dto, ft)
    if kind == "summary":
        result = ret(dbm.stats_summary_range(conn, ledger_id, dfrom, dto))
    elif kind == "category":
        # 结果与附件同源（id/cnt 非金额键，_yuan 白名单下原样通过，模型可用于追问定位）
        result = ret(cats)
    else:
        # 日历按问句区间取数（rng=month 时 dfrom/dto 即整月，与原口径等价）；
        # 跨月自定义区间（如 11 月初问「上周」）整月口径会漏另一月的天
        result = ret(dbm.stats_calendar(conn, ledger_id, dfrom=dfrom, dto=dto))
    attach = _attach(label, dfrom, dto, ft,
                     [{"name": c["name"], "net": c["net"]} for c in cats])
    hint = (args.get("category") or "").strip()
    if hint:
        # 命中判定与取数同一口径（评估 R-06）：先把简称归一化到规范分类名（「餐饮」→「餐饮美食」），
        # SQL 侧按归一化名精确匹配——旧版 matched 用模糊判定、取数用精确匹配，
        # 简称命中时 matched=true 却查不出明细（items 恒空、前端显示矛盾）。
        hit = next((c["name"] for c in cats if hint in c["name"] or c["name"] in hint), None)
        attach["category"] = hit or hint
        attach["matched"] = hit is not None
        if hit:
            # 命中：流水卡片数据（txRow 所需列）+ 总笔数（COUNT OVER 一次取回；≤5 直接全显，>5 出缩略+点击看全部）
            rows = dbm.fetch_tx_rows(conn, ledger_id, flow=ft, dfrom=dfrom, dto=dto,
                                     category=hit, limit=5, over_count=True)
            attach["items"] = [{k: v for k, v in dbm.tx_to_dict(r).items() if k != "cnt"} for r in rows]
            attach["total"] = rows[0]["cnt"] if rows else 0
    return result, attach


def _date_anchor() -> str:
    """预计算的相对日期锚点：模型不必自己做日期换算，直接取用（周一为一周之始）。"""
    t = datetime.date.today()
    mon = t - datetime.timedelta(days=t.weekday())          # 本周一
    lmon, lsun = mon - datetime.timedelta(days=7), mon - datetime.timedelta(days=1)
    first = t.replace(day=1)
    last_month_end = first - datetime.timedelta(days=1)
    last_month_first = last_month_end.replace(day=1)
    def d(x): return x.strftime("%Y-%m-%d")
    return (f"今天是 {d(t)}（星期{'一二三四五六日'[t.weekday()]}）。"
            f"本周：{d(mon)}~{d(mon + datetime.timedelta(days=6))}；"
            f"上周：{d(lmon)}~{d(lsun)}；"
            f"本月：{t.strftime('%Y-%m')}；上月：{last_month_end.strftime('%Y-%m')}"
            f"（{d(last_month_first)}~{d(last_month_end)}）；今年：{t.strftime('%Y')}。"
            "问周/区间/最近N天时用 range=custom（from/to 用上面的日期，含当天），不要自己算日期。")


def _chat_system(ledger_id: int, readonly: bool = False) -> str:
    """对话查账 system prompt（_chat_llm 专用，独立成函数只为把 40 行路由/纪律文案
    挪出主循环体；取数失败抛异常由调用方转 error 事件）。
    readonly=当前用户对账本只有只读权限：记账那条规则改成直接说明，不出草稿。"""
    cat_list, acc_list, few = _booking_context(ledger_id)
    attr_list = _member_roster(dbm.connect(), ledger_id)
    nl = chr(10)
    book_rule = (
        "1) 记账（在描述已发生的消费/收入/转账，如「今天早餐5块」）→ 调用 create_transactions 整理成条目草稿；"
        "不要自己写记账结果文字，也不要声称已经记好账（确认由用户在前端卡片上完成）。"
        if not readonly else
        "1) 用户描述消费/收入/转账想记账时：这个用户对账本只有只读权限，不能记账，不要调用任何工具，"
        "只用一句话回答：这本账是别人共享给你的只读账本，不能在这里记账，需要记账请找账本所有者把权限改成读写。")
    return (
        "你是记账助手，先判断用户这句话是记账还是查账：" + nl +
        book_rule + nl +
        "2) 查账（在问花销/收入/统计）→ 必须先调用 query_stats 拿到数据，再按问题的时间范围用自然语言回答，"
        "金额单位元；禁止不查就回答数字。" + nl +
        "查账时间范围不预设，按用户问题解析：整月/某月/上月用 range=month，某年/去年用 range=year，"
        "问「总共/一共/全部/累计」用 range=all，周/区间/最近N天按下方日期锚点用 range=custom；"
        "问题没提时间则默认当月。" + nl +
        "成员（归属，用户说的「用户/家里人/成员们/谁」即指账本成员）：" + (attr_list or "（暂无）") +
        "。成员人数以此清单为准，问「几个用户/几个成员/都有谁」时直接按清单回答人数和名单。" + nl +
        "问「几个人/每位成员/每人/人均/平均/AA/谁花得最多/谁垫付了」→ query_stats kind=attribution："
        "结果自带总额、人数、人均、每人差额，直接引用结果里的数字，不要自己算；"
        "成员列表竖向对齐：成员名右补空格到最长名的显示宽度（中文名按 2 个半角空格宽折算）"
        "再接「：支出 X 元」，使冒号和金额上下对齐。输出纪律（严格遵守，宁可少给不可多给，"
        "只回答用户问到的内容）：问「每人/各成员支出」时只报对齐的每人支出和总额，"
        "人均、差额一律不得出现；人均只在问「人均/平均」时给；"
        "差额只在问「AA/结算/谁垫付/差额」时给，且只报带正负号的数字"
        "（正负号已表意，不缀「多付/少付」等解释文字）；"
        "结果已包含账本里的全部用户（没记账的为 0 元并已计入人均与结算方案）；"
        "用户明确问 AA/怎么结算/谁该给谁多少钱时，转账方案直接引用结果的 settlement 字段"
        "（后端已算好且收支守恒），严禁自行计算或改动谁给谁多少。" + nl +
        "其他维度路由：问「趋势/每月花多少/最近几个月」→ kind=trend；「人情往来/随礼/谁没还礼」"
        "→ kind=renqing（人情问句没提时间一律 range=all 全量，与统计页一致——人名的往来是历史概念，"
        "默认当月会漏旧账；提到本月/今年等才按区间；balance 方向按结果 note 解释引用）；"
        "「每个账户/某账户花了多少」→ kind=account；"
        "「预算/还剩多少/超支了吗」→ kind=budget——同样只回答问到的内容，列表类竖向对齐。" + nl +
        "同一回合只允许调用一次 create_transactions，且记账时不要调用 query_stats。" + nl +
        _AMOUNT_DATE_RULE + nl +
        _GIFT_RULE + nl +
        _TYPE_RULE + nl +
        _date_anchor() + nl +
        "可用分类：" + cat_list + "。可用账户：" + acc_list + "（" + _ACCOUNT_RULE + "）。" + nl +
        "用户历史记账习惯（备注→分类）：" + nl + few)


def _chat_llm(query: str, ledger_id: int, readonly: bool = False) -> Iterator[dict]:
    """对话式记账/查账（function calling），产出结构化事件（text/stats/booking/error）。
    模型自行判断：记账 → create_transactions 出草稿卡片；
    查账 → query_stats 后流式回答。统计范围不预设（scope=auto），时间词由模型按日期锚点解析。
    readonly=当前用户对账本只有只读权限：不给模型记账工具（提示词同步改口，见 _chat_system），只查账。
    上下文取数（分类/账户/成员清单查库）与条目兜底同罩异常：查库在 try 外时磁盘
    I/O/长锁异常会沿生成器链穿出——SSE 中途裸断流（无 error 事件无 [DONE]）且无本地兜底。"""
    client = _client()
    if not client:
        yield {"error": _NO_KEY_HINT}
        return
    model = config.load()["llm"]["model"]
    try:
        system = _chat_system(ledger_id, readonly)
    except Exception as e:
        yield {"error": _zh_error(e)}
        return
    tools = [t for t in CHAT_TOOLS
             if not (readonly and t["function"]["name"] == "create_transactions")]
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": query},
    ]
    booking = None
    try:
        for _round in range(3):
            resp = client.chat.completions.create(model=model, messages=messages,
                                                  tools=tools, stream=False)
            msg = resp.choices[0].message
            if msg.tool_calls:
                messages.append({"role": "assistant", "content": "", "tool_calls": [
                    {"id": tc.id, "type": "function", "function": {
                        "name": tc.function.name, "arguments": tc.function.arguments}}
                    for tc in msg.tool_calls]})
                for tc in msg.tool_calls:
                    if tc.function.name == "create_transactions":
                        # 记账意图：只产出草稿，本回合到此为止（前端渲染卡片等用户确认）
                        booking = json.loads(tc.function.arguments or "{}")
                        continue
                    result, attach = _run_tool(ledger_id, json.loads(tc.function.arguments or "{}"))
                    if attach is not None:
                        # 图表附件推给前端（环形图/明细缩略），不进模型上下文
                        yield {"stats": attach}
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})
                if booking is not None:
                    break
                continue
            # 最终回答 → 流式转发
            for piece in _stream(client, messages, model):
                yield {"text": piece}
            break
    except Exception as e:
        yield {"error": _zh_error(e)}
    if booking is not None:
        try:
            items = _booking_items(booking.get("items") if isinstance(booking, dict) else None,
                                   ledger_id, query)
        except Exception as e:
            # _booking_items 对条目已逐字段容错，能穿到这里的属真异常：记日志定位，
            # 不再静默吞成空（此前用户只见模型"什么都没说"，服务端无痕）
            _log.warning(f"booking 规范化失败: {type(e).__name__}: {e}")
            items = []
        if items:
            yield {"booking": {"items": items, "text": query}}


# 图片记账的提示词。一张图可能是一张小票，也可能是购物 App 的订单列表截图/支付记录截图，
# 里面有多笔——逐笔提取，一单一笔。可用分类清单由 parse_receipt 接在后面。
# name/note 各类图统一：name 写商家或店铺名，note 写买了什么（真机上模型对订单截图本来就这么写，
# 且购物 App 的商品名很长，当名称会很难看；也与单张小票一直以来的格式一致）。
# 账单详情页、支付成功页的填法写在规则 8 里，name、note 的字段说明里也各提一句（12-06 真机反馈：
# 支付宝账单详情页的「商品说明」是个店名，模型把它当成了 name）——同一种情况两处说法不一致时，
# 模型会只听字段说明的。这两类页面还让模型照抄「收款方全称」（payee），随条目存进 ai_meta：
# 用户改过名称的条目按它记规则，见 learn_name_fix。
# 输出是一个列表 orders，不该记的也在里面、只是带 skip_reason，不分成两个列表：真机上模型认出了
# 被截掉的订单、原因也照规则写了，却把它放进了要记的那个列表。规则 1、3、4 与 paid_line 字段
# 都来自真机反馈——模型会拿相邻订单的内容补被截掉的那个，也会把只截到上半截的订单当完整的，
# 所以「卡片完不完整」不让模型判，见 parse_receipt 的同图对照。规则 2 的账单部分和规则 5 来自
# 模拟验证：微信、支付宝账单截图里，模型会把花呗还款、转账记成支出，把商家退款记成收入。
RECEIPT_PROMPT = (
    "这张图片是付款凭证，可能是：单张小票或发票；购物 App 的订单列表截图（淘宝、天猫、京东、"
    "拼多多等，一屏里有多笔订单）；支付记录或账单截图；支付宝、微信的支付成功页或账单详情页"
    "（一页只有一笔）。请先数清图里有几张订单卡片（cards，图顶、"
    "图底只露出一部分的也算一张），再把每一个订单（或每一张小票、支付记录里的每一行）按从上到下"
    "的顺序逐个列进 orders，一个订单一个元素；订单列表截图里 cards 和 orders 的个数要一致，"
    "不完整的订单也不能省。只返回 JSON，不要多余文字：\n"
    '{"cards":图里订单卡片的张数,不是订单列表截图给 0,'
    '"orders":[{"type":"expense 或 income","amount":金额数字(单位元,正数,页面上的负号不要带,订单用实付款),'
    '"date":"图上的日期时间,照原样写,如 2026-11-26 21:42 或 11.26;图上没有给空串",'
    '"category_name":"最贴近的一级分类(必须从可用分类里选;没有合适的支出选「其他」、收入选「其他收入」)",'
    '"name":"商家或店铺名,如 星巴克/优衣库;账单详情页、支付成功页写最上面的商家名;没有店铺的写商品名;识别不出给空串",'
    '"note":"买了什么:商品名和规格数量,或小票上的品项摘要,如 拿铁咖啡/苹果2个;账单详情页、支付成功页写「商品说明」那一行;没有给空串",'
    '"payee":"账单详情页、支付成功页「收款方全称」(微信写作「商户全称」)那一行的原样文字,如 杭州肯德基有限公司;图上没有给空串",'
    '"paid_line":"这个订单卡片最下面「实付款」那一行的原样文字,如 11.26 实付款 ¥99.00;'
    '卡片上没有这一行、或这一行不在图里,给空串",'
    '"skip_reason":"不该记的原因,按规则 3、4、5 写;该记的给空串"}]}\n'
    "规则：\n"
    "1. 订单列表截图里每个订单是一张卡片：最上面一行是店铺名和订单状态，中间是商品图、商品名和"
    "价格，最下面是「实付款」和日期。每个订单的店铺、商品、金额、日期都必须取自它自己这张卡片，"
    "不能拿相邻订单的内容来补。\n"
    "2. 该记的订单每个算一笔：amount 用该订单的实付款；一个订单买了多件商品也只算一笔；"
    "skip_reason 给空串。支付记录或账单截图里每一行算一笔：付出去的 type 写 expense，收到的写 "
    "income；date 取这一行所属的日期标题加这一行上的时间，如 11.23 08:15。\n"
    "3. 订单卡片的上边缘是店铺名那一行，下边缘是「实付款」那一行和操作按钮。卡片有一部分被截图"
    "边缘切掉就不完整：不完整的订单照样列进 orders，skip_reason 写明缺了什么，这样它不会被记、"
    "只会在回复里提示；不能因为它不完整就不列。图的最上方只有某个订单"
    "的下半截（看得到实付款、物流和按钮，却看不到它的店铺名和商品名）的，name 写「被截掉的订单」，"
    "skip_reason 写「只截到一半，看不到店铺和商品名」；图的最下方只有某个订单的上半截（看得到店铺名、"
    "商品名和标价，却看不到「实付款」那一行和按钮）的，skip_reason 写「只截到一半，看不到实付款」，"
    "paid_line 给空串。\n"
    "4. 订单状态写着待付款、等待买家付款、待支付、已取消、已关闭、交易关闭、退款成功、已退款、"
    "退款中的不要记，但也要列进 orders，skip_reason 写订单上显示的状态。「极速退款」「退款/售后」"
    "「申请退款」是按钮，「7天价保」是服务标签，都不表示订单已退款，订单照常记（skip_reason 给空串）。\n"
    "5. 转账、还款（如花呗还款、信用卡还款、借呗还款）、余额宝或零钱通的转入转出、商家退款（如"
    "退款到余额），这些既不是消费也不是收入，不要记，但也要列进 orders，skip_reason 写「转账」「还款」"
    "或「退款」。红包照常记：发出去的红包是支出，收到的红包是收入。\n"
    "6. 搜索框、筛选标签、广告横幅、优惠券这些界面内容不是订单，不要列进 orders。\n"
    "7. 单张小票或发票整张算一笔，orders 里只放一个元素，skip_reason 给空串。\n"
    "8. 支付宝、微信的账单详情页和支付成功页一页只有一笔：最上面是商家名、金额和交易状态，下面"
    "一条条列着支付时间、付款方式、商品说明。整页算一笔，name 写最上面的商家名，note 写「商品说明」"
    "（有的写作「商品」）那一行的文字，没有这一行给空串。「商品说明」常常是门店名，它是备注，不要"
    "当商家名写进 name；「收款方全称」（微信写作「商户全称」）也不写进 name，只照抄进 payee。例如"
    "最上面是「瑞幸咖啡」、「商品说明」是「西湖区文三路店」，name 写「瑞幸咖啡」，note 写「西湖区文三路店」。"
)

def _receipt_date(raw) -> str:
    """图上的日期 → ISO（给空串 = 图上没有或认不出，由上层兜底成今天）。只写了月日的（订单
    列表截图常见，如「11.26」「11月26日」）补年份：订单不会在未来，取不晚于今天的最近一次，
    比今天晚的只能是去年的（留 2 天容设备时钟差）。"""
    raw = str(raw or "").strip()
    m = re.fullmatch(r"(\d{1,2})[.\-/月](\d{1,2})日?(.*)", raw)
    if m:
        today = datetime.date.today()
        try:
            d = datetime.date(today.year, int(m[1]), int(m[2]))
            if (d - today).days > 2:
                d = d.replace(year=today.year - 1)
            raw = d.isoformat() + m[3]
        except ValueError:
            return ""
    return dbm.iso_date_ok(raw) or ""

def _receipt_item(raw: dict) -> dict:
    """识别出的一笔 → 条目（与文字记账的 _booking_items 同口径：日期没有或认不出按今天）。
    amount 此刻是分——词典兜底（红包切分、苹果大额按分判断）和查重都用分，parse_receipt 返回前
    换回元。yuan_to_cents 是防 inf/nan 的单点（裸 Infinity/NaN 非法 JSON，前端 JSON.parse 直接炸）。
    ai_meta 记识别时的名称（rec）和收款方全称（payee，有才带）：随条目存进流水，用户改了名称
    时 learn_name_fix 靠它们记规则。"""
    cents = abs(yuan_to_cents(raw.get("amount") or 0) or 0)   # 页面把支出显示成 -24.58，模型会照抄负号：去掉，方向由 type 决定
    out = {"type": "income" if "income" in str(raw.get("type") or "") else "expense",
           "amount": cents,
           "date": _receipt_date(raw.get("date"))[:16] or datetime.date.today().isoformat(),
           "category_name": str(raw.get("category_name") or ""),
           "name": str(raw.get("name") or ""), "note": str(raw.get("note") or "")}
    payee = str(raw.get("payee") or "").strip()
    out["ai_meta"] = {"rec": out["name"], **({"payee": payee} if payee else {})}
    _kw_fallback_category(out, lexicon_first=True)   # 词典先于模型（与账单导入同序），模型给的分类兜底
    return out


def apply_name_fixes(ledger_id: int | None, items: list) -> None:
    """账本里记过的名称修正，图片识别与账单导入共用：条目名是用户以前改过的，先照规则改。
    规则按收款方全称（payee）先查、识别/解析出的名称（rec）再查；ai_meta 里没有 rec 的
    （导入的预览行）把当前名称记成 rec、merchant 记成 payee，之后改名才有得学（learn_name_fix）。
    命中把 name 换掉，fix_from 记改名前的名称，界面据此提示一句；分类各自已经定过，不跟着变。
    名称已经等于规则目标时不动：导入的预览→确认靠页面回传，重复应用也无效果。"""
    if not (ledger_id and items):
        return
    rules = dict(dbm.connect().execute(
        "SELECT src, name FROM name_fixes WHERE ledger_id=?", (ledger_id,)).fetchall())
    for it in items:
        meta = it.get("ai_meta") or {}
        if "rec" not in meta:
            meta = {"rec": str(it.get("name") or "")}
            if it.get("merchant"):
                meta["payee"] = str(it["merchant"])
            it["ai_meta"] = meta
        fix = rules.get(meta.get("payee")) or rules.get(meta.get("rec"))
        if fix and fix != it.get("name"):
            it["fix_from"], it["name"] = it["name"], fix


def learn_name_fix(c, ledger_id: int, meta, name: str) -> None:
    """图片识别的条目（ai_meta 带 rec）保存时，名称和识别出来的不一样就是用户改的：记下「下次
    识别成这样，照着改」。关键字优先用收款方全称：它是登记的公司名，比模型每次读出来的商家名稳，
    同一家公司的别的门店也套得上——但只在新名称是公司名里的一部分时才这样记（「赵一鸣」在
    「宜春市赵一鸣商贸有限公司」里）；不然只按识别出的名称记，免得把「美团外卖」改成「外卖」
    以后，同一个收款方（美团的平台公司）下的「美团打车」也被改成「外卖」。
    同一笔的新名称顶掉它原来的规则（按收款方全称记的、按名称记的都算）。名称改回识别出的那个时，
    把它改成别的名称的规则撤掉；改成的正好就是这个名称的规则留着——模型这次自己认对了，
    不代表以后每次都对，所以没改过名称的条目不会新记出规则来。
    不是图片识别的条目（没有 rec）不动。"""
    meta = meta if isinstance(meta, dict) else {}
    if "rec" not in meta or not name:
        return
    rec, payee = str(meta["rec"] or ""), str(meta.get("payee") or "")
    if name == rec:
        c.execute("DELETE FROM name_fixes WHERE ledger_id=? AND src IN (?,?) AND name<>?",
                  (ledger_id, payee, rec, name))
        return
    c.execute("DELETE FROM name_fixes WHERE ledger_id=? AND src IN (?,?)", (ledger_id, payee, rec))
    src = payee if payee and name in payee else rec
    if src:
        c.execute("INSERT INTO name_fixes(ledger_id, src, name) VALUES(?,?,?)", (ledger_id, src, name))

def _skip_reason(r: dict) -> str:
    """这一笔没记的原因，空串 = 该记。没填 skip_reason 时，name/note 里出现提示词让它写的
    「被截掉」「只截到一半」也按被截掉处理——真机上模型认出了被截掉的订单、原因也照规则
    写了，却把它留在了要记的那些里、没填原因字段。"""
    text = f"{r.get('name') or ''} {r.get('note') or ''}"
    return (str(r.get("skip_reason") or "").strip()
            or ("只截到一半，看不到店铺和商品名" if "被截掉" in text or "只截到一半" in text else ""))

def _has_paid_line(r: dict) -> bool:
    """模型有没有抄到这个订单卡片的「实付款」那一行（淘宝、天猫的订单卡片最下面都有；
    京东的订单列表没有这一行，整张图都对不上，下面的同图对照就不生效）。"""
    return "实付款" in str(r.get("paid_line") or "")

def _has_name(r: dict) -> bool:
    """模型有没有给这个订单抄到名称（店铺名或商品名，完整的订单卡片总有一个）。"""
    return bool(str(r.get("name") or "").strip())

def _card_count(v) -> int:
    """模型报的订单卡片张数（提示词要的是数字，写成「3张」也认），认不出算 0（不比）。"""
    m = re.search(r"\d+", str(v or ""))
    return int(m.group()) if m else 0

def _skipped_note(rows) -> str:
    """没记的订单 → 给用户看的一句说明，每笔带没记的原因（_skip_reason），如「未识别 1 笔：
    天猫超市 ¥21.56，原因：只截到一半，看不到实付款」；没有给空串。"""
    parts = []
    for r in rows:
        cents = abs(yuan_to_cents(r.get("amount") or 0) or 0)   # 显示同样不带负号
        amt = f" ¥{cents / 100:.2f}" if cents else ""
        parts.append(f"{r.get('name') or '一笔订单'}{amt}，原因：{_skip_reason(r) or '未说明'}")
    return f"未识别 {len(parts)} 笔：{'；'.join(parts)}" if parts else ""

def parse_receipt(path: str, ledger_id: int | None = None) -> dict:
    """图片 → 记账条目（视觉模型识别，提示词见 RECEIPT_PROMPT）。
    返回 {"items": [条目...], "skipped": 说明} 或 {error}。条目字段：type、amount(元，
    识别不出给 0)、date(图上没有或认不出给今天)、category_name、name、note、ai_meta(识别时的
    名称 rec、收款方全称 payee)；名称被账本里的修正规则改过的条目另有 fix_from(识别出的名称)。
    skipped 是一句
    给用户看的说明（图里有但没记的订单：未付款/已取消/退款/截断看不全；以及模型报的卡片张数
    比它列出的多时的一句提示），没有给空串。一条都
    没识别到按 error 返回，说明附在里面。给 ledger_id 时可用分类用该账本一级分类清单
    （_top_cat_names 单源，自建分类可被选中），每条附 category_id（_cat_ids 单点）与同日同额的
    重复提示 dup_hint（订单列表截图容易拍重叠、消息通道会重发同一张图）——App 前端直接用 id 建卡。"""
    client = _client(vl=True)
    if not client:
        return {"error": "未配置 API Key（文本或视觉任一即可，设置页填写）"}
    cfg = config.load()["llm"]
    model = cfg.get("vl_model") or ""
    if not model:
        return {"error": "当前平台未配置视觉模型，图片记账不可用（设置页填写视觉模型）"}
    try:
        b64 = base64.b64encode(Path(path).read_bytes()).decode()
        # 可用分类：带 ledger 用该账本一级分类清单（与文字记账同一单源，自建分类才能被
        # 选中），空清单/不带 ledger 回落内置清单
        cat_hint = _top_cat_names(ledger_id) or \
            "餐饮美食/日用百货/数码电器/服饰装扮/交通出行/医疗健康/充值缴费/住房物业/教育培训/工资薪酬"
        resp = client.chat.completions.create(
            model=model, temperature=0,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": RECEIPT_PROMPT + "可用一级分类：" + cat_hint + "。"},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}]}])
        txt = (resp.choices[0].message.content or "{}").strip()
        # 模型原始回答留痕：真机上识别不对时，只有回复是看不出生成在哪一步的（它把哪个订单
        # 当成了什么、漏了什么），日志包里要能对回这张图
        _log.info(f"图片记账·模型回答：{txt[:2000]}")
        data = _json_payload(txt)
        rows = [r for r in (data.get("orders") if isinstance(data.get("orders"), list)
                            else [data] if data.get("amount") is not None else [])   # 旧的单对象形态（字段平铺）按一笔处理
               if isinstance(r, dict)]
        keep, drop = [], []
        for r in rows:
            (drop if _skip_reason(r) else keep).append(r)
        # 卡片完整与否不让模型自己判——模型只负责照抄，缺没缺在这里拿同一张图里别的订单对照
        # （真机上它先后把图底、图顶被截掉的订单都当成完整的记了）：别的订单有名称而它没有，
        # 是图顶只截到下半截的那个（有实付款，没有店铺和商品名）；别的订单都抄到了「实付款」
        # 那一行而它没有，是图底只截到上半截的，或者根本没付款。原因只写代码确实知道的事实：
        # 没付款、退款中的订单卡片上同样没有这一行，不能一口咬定是被截。京东的订单列表没有
        # 「实付款」这一行，整张图都抄不到，第二项对照自然不生效
        for has, reason in ((_has_name, "看不到店铺和商品名"), (_has_paid_line, "没有「实付款」那一行")):
            if any(map(has, keep)):
                drop += [dict(r, skip_reason=reason) for r in keep if not has(r)]
                keep = [r for r in keep if has(r)]
        items = [_receipt_item(r) for r in keep]
        apply_name_fixes(ledger_id, items)   # 账本里记过的名称修正（与导入共用，见函数注释）
        skipped = _skipped_note(drop)
        # 模型报的卡片张数比它列出的多：有订单被整个漏掉了（真机上漏过图底不完整的那张）。orders 里
        # 无从知道漏的是哪一笔，只能照实提示还有几笔没识别
        missing = _card_count(data.get("cards")) - len(rows)
        if missing > 0:
            skipped += ("；" if skipped else "") + f"图里可能还有 {missing} 笔订单没有识别，没有记"
        if not items:
            return {"error": "没有识别到可记账的小票或订单" + (f"（{skipped}）" if skipped else "")}
        _cat_ids(ledger_id, items)   # dict 与条目同构（type/category_name 同名字段），就地注记
        _dup_hints_safe(ledger_id, items)   # 查重按分比对，须在换回元之前；不带账本时这两个函数自己跳过
        for it in items:
            it["amount"] = round(it["amount"] / 100, 2)
        _log.info(f"图片记账：识别 {len(items)} 笔" + (f"，{skipped}" if skipped else ""))
        return {"items": items, "skipped": skipped}
    except Exception as e:
        # 带上 模型名@服务商域名:404 model_not_found 这类配置错位(视觉模型名与
        # base_url 服务商不匹配)用户可自行对照设置页排查
        return {"error": f"小票识别失败（视觉模型 {model} @ {_host(cfg.get('vl_base_url') or cfg.get('base_url'))}）：{_zh_error(e)}"}


EDIT_ROUND_SYSTEM = (
    "你是记账编辑器。根据用户这句话判断意图，只输出 JSON：" + chr(10) +
    '1) 修改当前记账草稿（未入库）：{"target":"draft","action":"revise","items":[...]} —— '
    "输出修改后的**完整**草稿数组，每项字段与记账解析器一致："
    + _ITEM_FIELDS_SPEC +
    "没被提到的项原样保留，可增删条目；"
    + chr(10) +
    '2) 修改账本里已有流水：{"target":"tx","action":"update","id":编号,"patch":{...}} —— '
    "patch 只含被改字段：amount(元)/category_name/account/date/name/note/merchant；"
    + chr(10) +
    '3) 删除已有流水：{"target":"tx","action":"delete","id":编号}；' + chr(10) +
    '4) 全新的记账（不是修改现有的）：{"target":"new"}；' + chr(10) +
    '5) 与草稿和流水都无关（查账、闲聊）：{"target":"none"}。' + chr(10) +
    "「第N笔/第二笔」指上下文清单里的编号；「52」即 52 元；「删掉第2笔」是 delete 不是 revise。"
)


def edit_round(text: str, draft_items: list | None, tx_rows: list | None,
               ledger_id: int) -> dict:
    """编辑回合：判断这句话是改草稿 / 改已有流水 / 全新记账 / 无关。
    输入只带草稿与已展示过的流水行（隐私口径与记账解析一致，不发全量账单）。
    返回 {target: draft|tx|new|none}，draft 附 items（已过 _booking_items 规范化），
    tx 附 {action: update|delete, id, patch?}；无 Key / 解析失败统一回落 none（上层走正常对话）。"""
    client = _client()
    if not client:
        return {"target": "none"}
    ctx = []
    if draft_items:
        ctx.append("当前记账草稿（未入库，编号即序号）：" + json.dumps(draft_items, ensure_ascii=False))
    if tx_rows:
        ctx.append("最近查询到的账本流水（id 即编号，可直接引用）：" + json.dumps(tx_rows, ensure_ascii=False))
    if not ctx:
        return {"target": "none"}
    out = _chat_json(client, chr(10).join(ctx) + chr(10) * 2 + "用户说：" + text, EDIT_ROUND_SYSTEM)
    if not isinstance(out, dict):
        return {"target": "none"}
    tgt = out.get("target")
    if tgt == "draft":
        raw = out.get("items")
        # 等长=就地改字段（与 bot_core._merge_receipts 同一对位口径）：模型漏回的键按位回填
        # 原草稿。契约要求回完整草稿，但「金额改成50」只回 [{"amount":50}] 很常见——不回填
        # 则日期落今天、账户落现金、名称变空；只回 {"date":..} 缺金额的条目更会被
        # _booking_items 整笔滤掉（草稿凭空删光）。模型显式给出的键（含置空）一律以模型为准；
        # 增删条目时位次错位，不回填。
        if isinstance(raw, list) and draft_items and len(raw) == len(draft_items):
            raw = [{**{k: v for k, v in o.items() if k != "no"}, **n} if isinstance(n, dict) else n
                   for o, n in zip(draft_items, raw)]
        items = _booking_items(raw, ledger_id, text)
        return {"target": "draft", "items": items}   # 空列表=全部删光，上层提示丢弃
    if tgt == "tx":
        try:
            tid = int(out.get("id"))
        except (TypeError, ValueError):
            return {"target": "none"}
        if out.get("action") == "delete":
            return {"target": "tx", "action": "delete", "id": tid}
        if out.get("action") == "update" and isinstance(out.get("patch"), dict):
            return {"target": "tx", "action": "update", "id": tid, "patch": out["patch"]}
    if tgt in ("new", "none"):
        return {"target": tgt}
    return {"target": "none"}


def chat(query: str, ledger_id: int, readonly: bool = False) -> Iterator[dict]:
    """_chat_llm 的兜底包装（结构化事件流；HTTP 边界用 sse_stream 序列化，
    bot 通道直接消费事件不再解析 SSE 文本）：
    流中出现错误且无任何产出（无 Key/网络故障/解析失败）→ fix_local 正则拆分
    补发 booking 事件（标题第一行 = 失败原因）。「产出」按非错误事件一律计——此前逐类
    枚举 text/booking 漏了 stats：查账句统计已推送、结尾流式断网时被正则拆成假账
    （「这个月加油300的是哪天」→ ¥300 支出草稿，直接入库模式下真入账）。
    readonly（只读成员）不走这个兜底：错误提示已随 error 事件发出，不能再补一张记不了的草稿。
    解析责任全在后端:LLM 可用走 LLM,不可用走正则,传输/前端层零感知。"""
    err, produced, err_msg = False, False, ""
    for ev in _chat_llm(query, ledger_id, readonly):
        if "error" in ev:
            err, err_msg = True, ev["error"]
        else:
            produced = True
        yield ev
    if err and not produced and not readonly:
        items = fix_local(query)
        _cat_ids(ledger_id, items)   # 兜底事件同带 category_id（fix_local 金额已是分，不走 _booking_items）
        _dup_hints_safe(ledger_id, items)   # 同日同额重复提示与 LLM 路径同口径
        if items:
            # 两行标题（失败原因 + 本地识别说明；微信端两行，App 折叠为空格）。原因沿用
            # 错误事件的中文提示——欠费时一律写「未配置 Key」会误导用户去查 Key
            title = f"{err_msg}\n本地识别到 {len(items)} 笔，日期为今天，请核对"
            yield {"booking": {"items": items, "text": title}}


_LOCAL_AMOUNT_RE = re.compile(r"([\u4e00-\u9fa5A-Za-z]{0,10}?)(?:¥)?(\d+(?:\.\d+)?)"
                              r"(万|块钱|元钱|块|元|毛|角|分)?(\d{1,2})?(?![年月日号点折])(?!\d)")

def _local_amount(m, tail: str) -> int:
    """单笔金额（分）：万按千补、毛/角按分补、块/元按角补（4块5=4.5 元、3毛5=0.35 元）。
    尾数 2 位仅对块/元生效=角分整写（4块50=4.50 元）；其余单位尾数只按 1 位读——
    「3毛50」是 3毛5=0.35 元（此前两位分支劫持毛/角算成 3.5 元，差 10 倍）、
    「1万50」按「1万5」=15000（口语无此写法，取最接近读法，绝不产 6 万）。
    前置的 isfinite 检查由调用方做（数百位长数字 float 溢出为 inf 直接弃行）。"""
    unit = m.group(3) or "块"
    yuan = float(m.group(2))
    if not re.search(r"块|元", unit) and len(tail) > 1:
        tail = tail[0]   # 非「元/块」单位的尾数只按 1 位补（万=千位、毛/角=分位）
    if "万" in unit:
        # 「随了1万5礼金」＝15000 元：1 万 = 10^6 分，万后孤数字按千补
        # （BOOKING 提示词同口径；离线兜底此前缺「万」会拆成「随了1元+万5元」）
        amount = round(yuan * 1_000_000)
        if tail:
            amount += int(tail) * 100_000
    elif re.search(r"毛|角", unit):
        amount = round(yuan * 10) + (int(tail) if tail else 0)
    elif "分" in unit:
        amount = round(yuan)   # 单位已是分
    else:
        if len(tail) == 2:
            return round((yuan + int(tail) / 100) * 100)   # 角分整写：4块50 → 4.50 元
        if tail:
            yuan += int(tail) / 10
        amount = round(yuan * 100)
    return amount

def _local_item(m, q2: str, today: str) -> dict | None:
    """fix_local 的单笔装配：金额换算→品名回退→收支方向收口→词典兜底分类。
    弃行（假账形态）返回 None。逻辑与拆分前逐字等价。"""
    tail = m.group(4) or ""
    # 裸金额（无品名且无单位）必须后随分隔符/句尾——「3名同事AA300」的 3 不是 ¥3；
    # 「1.5万」「15，」这类带单位/分隔的才是真金额
    nxt = q2[m.end():m.end() + 1]
    if not m.group(1) and not m.group(3) and nxt and not re.fullmatch(r"[，。,、\s]", nxt):
        return None
    amount = _local_amount(m, tail)
    name = m.group(1).strip().rstrip("的")
    # 句首裸金额（「1.5万买了手机」）：品名回退到金额后的尾词，cue/退款判定随新品名走
    tail_txt = re.split(r"[，。,、\s\d]", q2[m.end():m.end() + 10])[0].strip()
    if not name:
        name = tail_txt or "支出"
    # 6 位及以上裸数字（无单位）更像单号/手机号/取件码而非口语金额，弃之防巨额假账
    # （口语几乎不会裸说 ¥9999.99 这类数，会带「万」或单位）
    if len(m.group(2)) >= 6 and not m.group(3):
        return None
    if not (amount > 0 and not re.fullmatch(r"[月号日年点第共约块元万毛角分]", name)):
        return None   # 日期/序数字与单位字不成品名——「4块503」回溯出的品名"块"在此弃行
    ttype = "expense"
    cue = next((c for c in _CUE_IN + _CUE_FA if c in name), None)
    if name in _CUE_IN or name in _CUE_FA:
        # 裸动词前缀(「发了5000工资」):金额后的尾词才是品名,取到分隔符/数字为止
        if 0 < len(tail_txt) <= 8:
            name = tail_txt
    if "退款" in name:
        # 退款句：transfer 不计收支——既不虚增收入(旧版 cue 命中「到账/收到」判 income)
        # 也不虚增支出(移出 _CUE_IN 后纯「退款50」会落 expense),与 _TYPE_RULE 同口径
        cue = None
        ttype = "transfer"
    if cue:
        ttype = "income"
        if cue in _CUE_FA and "红包" in name:
            ttype = "expense"          # 发红包=给别人发,支出(与 _TYPE_RULE 同口径)
        rest = name[len(cue):] if name.startswith(cue) else ""
        if len(rest) >= 2:             # 「发工资8500」→工资；cue 非前缀（「老婆收到转账」）保留原词
            name = rest
    item = {"type": ttype, "amount": amount, "name": name, "date": today,
            "category_name": "", "account": "", "account_id": None, "note": ""}
    _kw_fallback_category(item)   # 离线兜底也分类（无 Key 时卡片不再全靠手动选）
    return item

def fix_local(q: str) -> list:
    """离线兜底拆分：
    只在 AI 请求失败时应急，不参与成功结果的渲染。先剥句首日期（中文/ISO 写法，避免
    「10月3号」的「月 3」被拆成假消费、「2026-11-01」的 11/01 入品名），再剥时长表达
    （30分钟），最后按「名称+数字+单位」逐笔拆出（块/元/毛/角/分/万，「4块5」=4.5、
    「1万5」=15000），日期今天；收入动词(发了工资/收到转账)切 income，「发红包」仍为
    支出；裸动词前缀时品名取金额后的尾词(「发了5000工资」→ 工资)。
    名称组可为空（句首裸金额「1.5万买了手机」合法），字符类只收中文/字母——`.` `-` `万`
    混进品名会把「1.5万」拆成 ¥50000 的历史缺陷即源于此。
    单笔装配在 _local_item（金额/品名/方向三段独立可读），本函数只剩句清洗与扫描。"""
    if not q:
        return []
    q2 = re.sub(r"^\s*\d{4}-\d{1,2}-\d{1,2}(?:\s*\d{1,2}:\d{2}(?::\d{2})?)?\s*", "", q)   # ISO 日期
    q2 = re.sub(r"^\s*(?:\d{2,4}\s*年|(?:去|前|今)年?)?\s*\d{1,2}\s*月\s*\d{1,2}\s*[号日]\s*", "", q2)
    q2 = re.sub(r"^\s*(今[天日]|昨[天日]|前天|大前天)\s*", "", q2)
    q2 = re.sub(r"\d+\s*分钟|\d+\s*小时", "", q2)   # 「30分钟」的「30分」不是 ¥0.3
    out = []
    today = datetime.date.today().strftime("%Y-%m-%d")
    # 结构：品名(可空) + 金额 + 单位 + 可选孤数字尾（「1万5」的 5 /「4块5」的 5，进捕获组
    # 才不会被 finditer 二次扫成假账）。两个前瞻共同阻断把整数拆段的回溯路径：
    # (?![年月日号点折]) 滤日期/序数/折扣语境，(?!\d) 禁止留下未消费的数字（「2026年」
    # 若允许回溯拆成 202+6 会凭空产出 ¥202.6）
    for m in _LOCAL_AMOUNT_RE.finditer(q2):
        if not math.isfinite(float(m.group(2))):
            continue   # 数百位长数字（float 溢出为 inf）：round(inf) 会 OverflowError 沿 SSE 中途断流
        item = _local_item(m, q2, today)
        if item is not None:
            out.append(item)
    return out