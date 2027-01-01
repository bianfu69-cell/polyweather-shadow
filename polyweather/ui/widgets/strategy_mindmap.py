"""Pure native Qt interactive strategy mindmap (QGraphicsView + QGraphicsScene).

Zero HTML, zero QWebEngineView: smooth antialiased Bezier connectors, wheel zoom
centered on cursor, click-drag pan, and a rich right-hand inspector panel showing
plain-Chinese logic, exact mathematical formulas, and live trading pitfalls.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsItem,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyleOptionGraphicsItem,
    QVBoxLayout,
    QWidget,
)

from polyweather.ui.theme import (
    AMBER,
    BG_CARD,
    BG_ELEVATED,
    BG_ROOT,
    BORDER,
    CYAN,
    GREEN,
    PURPLE,
    RED,
    TEXT_MUTED,
    TEXT_PRIMARY,
)


@dataclass
class MindmapNodeData:
    node_id: str
    title: str
    subtitle: str
    category: str
    color: str
    parent_id: str | None
    side: str  # "CENTER" | "LEFT" | "RIGHT"
    depth: int  # 0=root, 1=branch, 2=leaf
    summary_cn: str
    formula_text: str
    params_hint: str
    pitfalls_cn: list[str] = field(default_factory=list)


def _build_strategy_nodes() -> list[MindmapNodeData]:
    return [
        # ── Root ──────────────────────────────────────────────────────────
        MindmapNodeData(
            node_id="root",
            title="PolyWeather 量化终端",
            subtitle="零黑箱天气实盘体系",
            category="系统总览",
            color=CYAN,
            parent_id=None,
            side="CENTER",
            depth=0,
            summary_cn=(
                "本终端专为 Polymarket 天气温度市场打造，彻底杜绝黑箱信号与盲目跟单。"
                "所有价格、概率、队列深度、手续费、偏差修正与风控决策均以可验证公式实时计算，"
                "先在严格还原排队与真实成交的影子模拟盘（含 GitHub 云端 24h 托管）中验真，"
                "达标后方可手动解锁极简学费档实盘。"
            ),
            formula_text=(
                "单笔预期净值 (EV)\n"
                "EV = (p_cal - p_exec) × shares - fee(p_exec, type)\n\n"
                "官方手续费新规:\n"
                "  Maker (postOnly) : fee = 0.0000\n"
                "  Taker (吃单)      : fee = shares × 0.01 × p × (1 - p)"
            ),
            params_hint="影子盘默认本金 $100 | 最小下单 shares ≥ 5 | 云端统一账本单写防分叉",
            pitfalls_cn=[
                "严禁跳过影子盘验真直接上大仓位实盘。",
                "市场盘口价格往往已隐含专业气象台预期，切勿拿未校准原始模型强行对赌。",
                "引擎三（双边 MERGE 做市）运行于独立 $100 虚拟沙盒，云端模式自动禁用，不开放实盘。",
            ],
        ),
        # ── Branch 1: METAR_ARB (LEFT TOP) ────────────────────────────────
        MindmapNodeData(
            node_id="e1",
            title="引擎一：METAR 实况确定性套利",
            subtitle="已发生气温 → 消除不确定性",
            category="引擎一 · 实况套利",
            color=GREEN,
            parent_id="root",
            side="LEFT",
            depth=1,
            summary_cn=(
                "利用官方结算机场实时发布的 METAR 常规报文，实时锁定当日已经出现过的最高/最低温度。"
                "在 HIGH 市场中，若某高温档位上限已被突破，则该档位已确定淘汰 (DEAD)；"
                "若当日跨过次日首报，则最高/最低档位正式锁定胜负；进行中 (IN_PROGRESS) 时采用条件折叠极值评估。"
            ),
            formula_text=(
                "edge_net = p_det - ask_price - taker_fee(ask_price)\n"
                "其中 p_det = 1.000（仅在 DEAD / LOCKED_LOSE / LOCKED_WIN 时启用）\n\n"
                "进行中条件极值折叠 (IN_PROGRESS):\n"
                "  HIGH: T_day = max(obs_max_raw, rem_max)\n"
                "  LOW : T_day = min(obs_min_raw, rem_min)\n"
                "入场门槛: edge_net ≥ e1_min_edge (默认 1.5%)"
            ),
            params_hint="刷新周期 METAR 45s | 默认阈值 e1_min_edge = 1.5% | 允许吃单 Taker",
            pitfalls_cn=[
                "仅限官方 METAR 结算站点使用，非官方城市禁止触发确定性套利。",
                "务必区分当天当地时间 (local_date) 与 UTC 日期，跨时区极易误判次日首报。",
                "吃单前必须校验卖一档挂单深度与 minOrderSize ≥ 5 约束。",
            ],
        ),
        MindmapNodeData(
            node_id="e1_awc",
            title="AWC 原始报文",
            subtitle="直连 AviationWeather.gov",
            category="引擎一 · 数据源",
            color=GREEN,
            parent_id="e1",
            side="LEFT",
            depth=2,
            summary_cn=(
                "跳过二手天气网页与延迟聚合 API，直接拉取美国国家航空气象中心 (AWC) "
                "发布的原始 ICAO 机场 METAR 文本报文，确保与 Polymarket 结算规则同源、最低延迟。"
            ),
            formula_text=(
                "GET https://aviationweather.gov/api/data/metar\n"
                "    ?ids={ICAO}&format=json&hours=48\n\n"
                "字段校验: rawOb 含 ICAO + DDHHMMZ 时间戳 + 温度字段"
            ),
            params_hint="每 45 秒轮询一次 | 保留最近观测列表供人工核验",
            pitfalls_cn=[
                "部分机场存在短时停报或传感器故障，若长时间无新报文需人工复核。",
                "不要用第三方商业 App 的“体感温度”或“城市中心温度”替代机场实况。",
            ],
        ),
        MindmapNodeData(
            node_id="e1_speci",
            title="SPECI 排除与 T 组 0.1℃",
            subtitle="精度优先，排除特报干扰",
            category="引擎一 · 报文解析",
            color=GREEN,
            parent_id="e1",
            side="LEFT",
            depth=2,
            summary_cn=(
                "特选天气报文 (SPECI) 往往因阵风、能见度突变临时发布，部分结算口径仅采纳常规整点报文 (METAR)。"
                "解析温度时优先提取备注区 (RMK) 的高精度 T 组（精确到 0.1℃），没有 T 组时才回退至主体整数温度。"
            ),
            formula_text=(
                "if rawOb.startswith('SPECI'): skip()  # 计入 speci_skipped\n\n"
                "正则提取 T 组: RMK ... T(s_t)(ttt)(s_d)(ddd)\n"
                "  s_t = '0' → +  |  s_t = '1' → -\n"
                "  temp_c = sign × int(ttt) / 10.0   (精度 0.1℃)"
            ),
            params_hint="优先 T 组 0.1℃ | 自动记录被跳过 SPECI 数量",
            pitfalls_cn=[
                "主体温度 `24/18` 只有整数精度，遇到华氏度转换区间边界时可能差出 0.5°F。",
                "负温度 T 组第一位是 `1`，例如 `T1025...` 代表 `-2.5℃`，符号解析错会酿成大错。",
            ],
        ),
        MindmapNodeData(
            node_id="e1_round",
            title="向正无穷半入与次日首报",
            subtitle="math.floor(x + 0.5) 对齐结算口径",
            category="引擎一 · 结算口径",
            color=GREEN,
            parent_id="e1",
            side="LEFT",
            depth=2,
            summary_cn=(
                "Polymarket 官方温度结算采用向正无穷半入（`math.floor(x + 0.5)`），"
                "注意正数 `20.5 → 21`、而负数 `-8.5 → -8`（不同于 Python `round()` 的银行家舍入，"
                "也不同于 `Decimal.ROUND_HALF_UP` 对负数的对称远零处理）。"
                "同时只有监测到当地日期切换后的首条常规报文，才判定全天极值已封板。"
            ),
            formula_text=(
                "round_half_up(x) = math.floor(x + 0.5)\n\n"
                "边界验证:\n"
                "  20.5 → 21   (Python round(20.5) 会错成 20!)\n"
                "  -8.5 → -8   (Decimal.ROUND_HALF_UP 会错成 -9!)\n"
                "华氏换算: F = C × 9/5 + 32 后再执行 math.floor(F + 0.5)"
            ),
            params_hint="全天封板条件: obs_date > target_date 且为常规 METAR",
            pitfalls_cn=[
                "零下温度（如 -8.5℃）在冬季高纬城市尤为关键，必须使用 math.floor(x + 0.5)。",
                "夏令时 (DST) 切换周需特别关注机场 UTC 偏移量 `utc_offset_sec`。",
            ],
        ),
        MindmapNodeData(
            node_id="e1_lock",
            title="死档 NO 与进行中折叠收紧",
            subtitle="边界折叠 + 晚间带宽收紧",
            category="引擎一 · 交易执行",
            color=GREEN,
            parent_id="e1",
            side="LEFT",
            depth=2,
            summary_cn=(
                "在 HIGH 市场中，当 `obs_max_rounded > bucket.high` 时该档位已淘汰 (DEAD)，可直接买 NO。"
                "当日处于 `IN_PROGRESS` 时，全天极值受实况边界折叠约束（`max(obs, rem)` / `min(obs, rem)`），"
                "且核带宽结合预报提前期 `sigma_floor`（`0.95 / 1.50 / 1.85°C`）与晚间实况降温/升温收紧，残余不确定性大幅下降。"
            ),
            formula_text=(
                "HIGH 死档: obs_max_rounded > bucket.high ⇒ DEAD\n"
                "LOW  死档: obs_min_rounded < bucket.low  ⇒ DEAD\n"
                "进行中条件极值: HIGH=max(obs,rem) | LOW=min(obs,rem)\n"
                "按提前期 sigma_floor: 0.95°C (当日) / 1.50°C (次日) / 1.85°C (远期)\n\n"
                "死档买 NO 净边际: edge = 1.0 - ask_no - taker_fee(ask_no)"
            ),
            params_hint="重点关注 ask_no ≤ 0.975 且扣费净边际 ≥ 1.5% 的机会",
            pitfalls_cn=[
                "确认是“官方站点最终结算标准”而非“市场标题误读”（例如 ≤ 与 < 的开闭区间）。",
                "尾盘极端高价 NO（如 $0.99）单笔资金占用大、收益薄，注意资金周转与单城敞口。",
            ],
        ),
        # ── Branch 2: WEATHER_MAKER (RIGHT TOP) ───────────────────────────
        MindmapNodeData(
            node_id="e2",
            title="引擎二：气象校准 + 0费率 Maker",
            subtitle="V2 时窗过滤 · 单场限 1 笔 · 0% 挂单",
            category="引擎二 · 概率做市",
            color=CYAN,
            parent_id="root",
            side="RIGHT",
            depth=1,
            summary_cn=(
                "面对尚未发生的未来温度市场，引擎二融合三大中心 122 成员等权集成、阻尼机场偏差修正与向盘口收缩的贝叶斯后验，"
                "仅在 `FUTURE` 全天及 `IN_PROGRESS` 当地 `09:00` 前的 `HIGH` 市场中运行（`IN_PROGRESS LOW` 全天拦截，"
                "`:48–:58` 整点前避险仅在 `IN_PROGRESS` 生效），且同一 `event_slug` 最多只下 1 笔最优信号，TTL 硬封顶于当地 `09:00`/`00:00` 截止线。"
            ),
            formula_text=(
                "edge_maker = p_cal(side) - bid_price   (fee = 0)\n"
                "alpha_mid  = p_cal(side) - p_side_mid  ≥ e2_min_alpha (2.5%)\n"
                "单事件限额 : 每 event_slug 最多 1 笔 (跨 YES/NO 择优)\n\n"
                "双边分层入场门槛 (V2):\n"
                "  被动 YES (12¢-55¢): edge ≥ 6.0%\n"
                "  被动 NO  (70¢-82¢): edge ≥ 6.5% 且 EV/cost = edge/bid ≥ 8.0%"
            ),
            params_hint="时段: FUTURE + 09:00前HIGH | TTL 1200s(云端≥1800s) 封顶于 09:00/00:00 | 深度 ≥ $15",
            pitfalls_cn=[
                "切勿用 Taker 吃单去追引擎二的边缘概率优势，也禁止在日间实况毒流时段 (≥09:00 / IN_PROGRESS LOW) 挂单。",
                "高价 NO 若不限定 70¢-82¢ 与 ≥8% EV/cost 回报率，极易出现盈亏比失衡（赢小亏大）。",
            ],
        ),
        MindmapNodeData(
            node_id="e2_ens",
            title="3 大中心 122 成员等权集成",
            subtitle="ECMWF+GFS+ICON · horizon sigma_floor",
            category="引擎二 · 集合预报",
            color=CYAN,
            parent_id="e2",
            side="RIGHT",
            depth=2,
            summary_cn=(
                "通过 Open-Meteo Ensemble API 拉取全球三大核心数值中心（ECMWF IFS 51 + GFS 31 + ICON 40，"
                "合计 122 条温度轨迹，不含 GEM）。按模型族等权 `1/M` 加权平均，并根据预报提前期 (horizon) "
                "设置分段高斯核平滑下限 `sigma_floor`（`0.95 / 1.50 / 1.85°C`），防止远期集合过度自信。"
            ),
            formula_text=(
                "models = ['ecmwf_ifs025', 'gfs_seamless', 'icon_seamless']  (M ≤ 3)\n"
                "P_ens(bucket_i) = (1 / M) × Σ_{m=1..M} P_family_m(bucket_i)\n"
                "分段核平滑下限 sigma_floor (V2):\n"
                "  当日/短临: 0.95°C | 次日: 1.50°C | 远期 ≥2天: 1.85°C\n"
                "  σ_dress = sqrt(max(σ_floor² - ens_std², (0.35×σ_floor)²))"
            ),
            params_hint="模型族等权 1/M | horizon sigma_floor: 0.95 / 1.50 / 1.85°C",
            pitfalls_cn=[
                "若仅按成员数简单平均，ECMWF (51成员) 会天然比 GFS (31成员) 权重高出 64%，必须按模型族等权。",
                "远期预报若沿用近端低 σ_floor，会导致边缘档位概率低估、误触发假高优势 NO 挂单。",
            ],
        ),
        MindmapNodeData(
            node_id="e2_bias",
            title="阻尼机场偏差修正",
            subtitle="0.5 × (0.65×raw + 0.35×prior) 截断",
            category="引擎二 · 统计校准",
            color=CYAN,
            parent_id="e2",
            side="RIGHT",
            depth=2,
            summary_cn=(
                "数值预报输出网格均值，而机场跑道受热岛效应、海风或水泥地反射影响常有系统性温差。"
                "终端结合当天实况与过去 14 天先验偏差，按 65%/35% 混合后乘以 0.5 阻尼系数，"
                "并硬截断在 ±2.5°C / ±4.5°F 内，防止小样本过拟合。"
            ),
            formula_text=(
                "raw_live = mean(obs_actual - model_hourly_utc)\n"
                "raw_blended = 0.65 × raw_live + 0.35 × prior_mean_14d\n\n"
                "阻尼截断修正:\n"
                "  applied_bias = clamp(0.5 × raw_blended, -cap, +cap)\n"
                "  cap = 2.5°C  (华氏市场为 4.5°F)"
            ),
            params_hint="回看窗口最多 14 天 | 按 (ICAO, temp_mode) 独立维护",
            pitfalls_cn=[
                "换季阶段地表热容量剧变，切忌不加 0.5 阻尼和 ±2.5℃ 上限地全额套用偏差。",
                "单点误差超过 ±15℃ / ±27°F 的异常报文会被自动过滤为离群值。",
            ],
        ),
        MindmapNodeData(
            node_id="e2_bayes",
            title="贝叶斯向盘口收缩",
            subtitle="w ∈ {0.55, 0.40, 0.25} 动态权重",
            category="引擎二 · 后验融合",
            color=CYAN,
            parent_id="e2",
            side="RIGHT",
            depth=2,
            summary_cn=(
                "永远不要自负地认为公开气象 API 比真金白银砸出来的市场盘口更聪明。"
                "终端将归一化市场共识 `p_market` 作为先验，结合集成离散度与 NWS 一致性动态调整收缩权重 w，"
                "NWS 分歧时自动大幅压低模型话语权至 0.25。"
            ),
            formula_text=(
                "p_cal = w × p_ens + (1 - w) × p_market\n\n"
                "动态收缩权重 w:\n"
                "  w = 0.55  (集成紧密 std≤1.2°C/2.2°F 或 NWS 一致)\n"
                "  w = 0.40  (常规中性情景)\n"
                "  w = 0.25  (NWS 与模型显著分歧 nws_agrees == False)"
            ),
            params_hint="归一约束 Σ p_market = 1.0 | 同步校验与统一市场中价 Alpha ≥ 2.5%",
            pitfalls_cn=[
                "盘口价格若已剧烈波动而集合预报尚未更新（6h 一次），说明可能有新实况或雷达介入。",
                "当 NWS 预报与集成均值偏差超过 1.8℃ / 3.2°F 时，w 会降至 0.25 以防逆向选择。",
            ],
        ),
        MindmapNodeData(
            node_id="e2_nws",
            title="NWS 硬否决与 BSS 监控",
            subtitle="美站硬拦截 (K/PA/PH/TJ/PG) + 30笔门禁",
            category="引擎二 · 质控校准",
            color=CYAN,
            parent_id="e2",
            side="RIGHT",
            depth=2,
            summary_cn=(
                "对于美国及属地站点 (`K/PA/PH/TJ/PG`)，接入 NWS (`api.weather.gov`) 官方人工订正预报并实施硬否决 (hard veto)："
                "若缺失 NWS 预报或与集成均值分歧，直接拦截该站点引擎二挂单。"
                "同时每笔引擎二交易结算后自动写入 `bss_samples` 表，持续以 BSS 检验模型是否真正跑赢市场盘口。"
            ),
            formula_text=(
                "US Hard Veto: is_us_station (K/PA/PH/TJ/PG)\n"
                "  and (nws_temp is None or nws_agrees == False) ⇒ 拦截引擎二\n\n"
                "Brier Skill Score:\n"
                "  BSS = 1 - (BS_model / BS_market)\n"
                "实盘门禁要求: engine2_bss_samples ≥ 30 且 BSS > 0.0%"
            ),
            params_hint="美国站点 NWS 硬否决 | 门禁要求: 引擎二 BSS 样本 ≥ 30 笔且 BSS > 0.0%",
            pitfalls_cn=[
                "美国本地人工订正对海风/逆温常比纯全球模式更灵敏，NWS 缺失或分歧时硬否决可防重大逆向选择。",
                "少数几笔靠运气盈利不能说明模型有效，必须积累满 ≥30 笔已结算 BSS 样本。",
            ],
        ),
        # ── Branch 3: MERGE_SANDBOX (LEFT BOTTOM) ─────────────────────────
        MindmapNodeData(
            node_id="e3",
            title="引擎三：双边 MERGE 做市沙盒",
            subtitle="独立 $100 虚拟账本 · 云端禁用 · 永不实盘",
            category="引擎三 · 做市沙盒",
            color=PURPLE,
            parent_id="root",
            side="LEFT",
            depth=1,
            summary_cn=(
                "针对同一二元市场同时挂出 YES 与 NO 双边 Maker 买单。"
                "若双边皆以合计 ≤ 98.0¢ 成交，即可通过 MERGE 兑回 $1.00 现金锁定无风险价差。"
                "引擎三完全隔离于独立的 $100 虚拟沙盒账本中运行（仅本地桌面端可用，GitHub 云端模式自动禁用），不占用门禁资金，也永久不开放实盘。"
            ),
            formula_text=(
                "配对成本: sum_price = bid_yes + bid_no ≤ e3_max_pair_sum (0.980)\n"
                "点差过滤: e3_min_spread (2¢) ≤ spread ≤ e3_max_spread (5¢)\n"
                "理论毛利: gross_spread = (1.00 - sum_price) × shares\n"
                "云端覆盖: engine3_sandbox_enabled = False (仅本地沙盒运行)"
            ),
            params_hint="⚠ 独立 $100 虚拟沙盒 | 云端模式自动禁用 | 配对和 ≤ 98.0¢ | 单边超时 180s",
            pitfalls_cn=[
                "双边挂单极易先成交“走坏的那一边”（逆向选择），另一边永远挂不到。",
                "薄流动性市场（价差 30¢）存在严重假象陷阱，因此必须限定 max_spread ≤ 5¢。",
            ],
        ),
        MindmapNodeData(
            node_id="e3_post",
            title="双边 postOnly 挂单",
            subtitle="严控 2¢~5¢ 价差 · 零手续费排队",
            category="引擎三 · 报单策略",
            color=PURPLE,
            parent_id="e3",
            side="LEFT",
            depth=2,
            summary_cn=(
                "仅在买卖价差位于 `2¢ ~ 5¢` 健康区间、且 YES 与 NO 双边被动买价之和 ≤ `0.980` 时，"
                "才以同一个 `pair_group_id` 在独立沙盒账本中发起成对 `postOnly` 限价单。"
            ),
            formula_text=(
                "pair_group_id = f'PAIR-{short_uuid}'\n"
                "0.02 ≤ spread ≤ 0.05  (拒绝 >5¢ 的薄盘陷阱)\n"
                "要求: YES_bid + NO_bid ≤ 0.980 且双方 shares ≥ 5"
            ),
            params_hint="独立 $100 沙盒现金池 | 最多同时 3 对活跃双边做市",
            pitfalls_cn=[
                "若其中任意一腿价格越过对侧卖一价会被 postOnly 拒单，必须整组撤回。",
                "资金按双边全额在沙盒账本中冻结，避免出现单边成交后无余钱维持另一边。",
            ],
        ),
        MindmapNodeData(
            node_id="e3_leg",
            title="真实成交防瘸腿",
            subtitle="严控 ONE_LEGGED_EXPOSED",
            category="引擎三 · 状态监控",
            color=PURPLE,
            parent_id="e3",
            side="LEFT",
            depth=2,
            summary_cn=(
                "模拟撮合器严格监听真实 WebSocket 逐笔成交流 (TradePrint) 并扣除前方排队量。"
                "一旦只有一腿成交、另一腿仍悬空，持仓立即标记为危险状态 `ONE_LEGGED_EXPOSED`，并启动 180 秒倒计时。"
            ),
            formula_text=(
                "if leg_A == FILLED and leg_B == OPEN_ORDER:\n"
                "  pos_A.status = 'ONE_LEGGED_EXPOSED'\n"
                "  start_timer(e3_one_leg_timeout_sec = 180s)"
            ),
            params_hint="超时 180s 自动撤挂单评估止损 | 账本独立统计“单边瘸腿”次数",
            pitfalls_cn=[
                "单边暴露本质上变成了一次毫无气象模型支撑的裸方向性赌博。",
                "高频波动时段（如机场刚发新 METAR 报文）应避免做市。",
            ],
        ),
        MindmapNodeData(
            node_id="e3_unwind",
            title="相对点差逆向漂移止损",
            subtitle="5s 宽限期 · adverse_drift > 2.5¢ 强平",
            category="引擎三 · 止损机制",
            color=PURPLE,
            parent_id="e3",
            side="LEFT",
            depth=2,
            summary_cn=(
                "单边成交后先给予 `5s` 宽限期 (`_E3_GRACE_SEC = 5.0s`) 过滤瞬时盘口抖动；"
                "随后持续监控跨对侧卖一价相对于初始进场点差的逆向漂移 `adverse_drift`。"
                "一旦逆向漂移超过 `2.5¢` 或单边暴露满 `180s`，立即撤销悬空挂单并按最优买一 VWAP 强平脱身 (UNWIND)。"
            ),
            formula_text=(
                "adverse_drift = (entry_price + other_best_ask) - (1.0 + entry_spread)\n"
                "unwind_condition (elapsed ≥ 5s 宽限期后):\n"
                "  (adverse_drift > e3_max_adverse_drift [0.025])\n"
                "  OR (elapsed_sec ≥ 180s)\n"
                "⇒ 撤销未成交腿 + 按买方 VWAP 止损平仓 (status='UNWOUND')"
            ),
            params_hint="宽限期 5s | 默认逆向漂移容忍 0.025 (2.5¢) | 单边超时 180s",
            pitfalls_cn=[
                "刚成交瞬间的盘口撤单空窗期若无 5s 宽限极易误触发强平。",
                "平仓时要同时计入 Taker 手续费与多档买单 VWAP 滑点。",
            ],
        ),
        MindmapNodeData(
            node_id="e3_merge",
            title="满额配对 MERGE",
            subtitle="YES + NO → 实时回收 $1.00",
            category="引擎三 · 资金周转",
            color=PURPLE,
            parent_id="e3",
            side="LEFT",
            depth=2,
            summary_cn=(
                "当同一 `condition_id` 下的 YES 与 NO 双腿均已持有时，无需苦等天气市场到期结算！"
                "系统可自动或手动按 `condition_id` 合并 (MERGE)，每组 1 YES + 1 NO 瞬间兑回 $1.00 沙盒现金。"
            ),
            formula_text=(
                "pair_shares = min(yes_shares, no_shares)\n"
                "payout_usd  = pair_shares × $1.00\n"
                "net_pnl     = payout_usd - (yes_cost + no_cost + fees)\n"
                "sandbox_cash += payout_usd   (零到期等待!)"
            ),
            params_hint="支持在【委托与账本】页按 condition_id 一键手动触发 MERGE",
            pitfalls_cn=[
                "手动合并需确保同一 `condition_id` 同时存在活跃的 YES 与 NO 持仓。",
                "引擎三盈亏独立统计在沙盒中，不污染引擎一+二的实盘门禁考核。",
            ],
        ),
        # ── Branch 4: RISK & GATE (RIGHT BOTTOM) ──────────────────────────
        MindmapNodeData(
            node_id="risk",
            title="风控与实盘通关门禁",
            subtitle="先活下来，再谈复利增长",
            category="风控与门禁",
            color=AMBER,
            parent_id="root",
            side="RIGHT",
            depth=1,
            summary_cn=(
                "量化交易死因九成不是模型不准，而是仓位过重、忽视最小下单规则与虚假回测自嗨。"
                "终端内置硬编码风控闸门、真实排队撮合与四项绿灯实盘通关门禁（仅考核引擎一+二），且支持随时一键急停。"
            ),
            formula_text=(
                "实盘门禁 (仅计引擎一+二，全部 4 项同时为 True):\n"
                "  1. settled_count        ≥ 30 笔\n"
                "  2. min(realized, total) > $0.00\n"
                "  3. engine2_bss_samples  ≥ 30 笔 且 BSS > 0.0%\n"
                "  4. all_time_max_dd      < 12.0%"
            ),
            params_hint="默认关闭实盘 | 强行越过门禁切真钱需 2 步高危弹窗确认",
            pitfalls_cn=[
                "未达标前绝对禁止抱有“充点小钱试试手感”的侥幸心理。",
                "任何异常行情或网络抖动都应先按下顶部【⛔ 一键急停】。",
            ],
        ),
        MindmapNodeData(
            node_id="r_fee",
            title="minSize≥5 与费率新规",
            subtitle="Polymarket 2026 规则对齐",
            category="风控 · 市场规则",
            color=AMBER,
            parent_id="risk",
            side="RIGHT",
            depth=2,
            summary_cn=(
                "Polymarket 天气市场存在官方最小下单份数 (`orderMinSize = 5 shares`) 与差异化费率新规。"
                "若你的目标金额在当前价格下换算出的 shares < 5，委托将被交易所直接拒单。"
            ),
            formula_text=(
                "shares = target_usd / limit_price\n"
                "硬约束: shares ≥ 5.0  (否则拒单或最小按 5 份评估成本)\n\n"
                "Taker fee = shares × 0.01 × p × (1 - p)\n"
                "Maker fee = 0.0  (postOnly 挂单免手续费)"
            ),
            params_hint="p = 0.50 时 Taker 单份费率峰值约 0.0025 (0.25¢)",
            pitfalls_cn=[
                "在高价档（如 $0.85）买 5 份需要 $4.25，已接近 $5 单笔上限，务必提前验算。",
                "极低价档（如 $0.05）虽然 $0.25 就能买 5 份，但流动性薄、误杀率高。",
            ],
        ),
        MindmapNodeData(
            node_id="r_tier",
            title="极简学费档 $100·$2-5·$12·$6",
            subtitle="用最小成本买真实市场反馈",
            category="风控 · 仓位管理",
            color=AMBER,
            parent_id="risk",
            side="RIGHT",
            depth=2,
            summary_cn=(
                "默认参数采用经验证的“极简学费档”：总本金 $100、单笔 $2-$5、单城最大敞口 $12、"
                "日内亏损熔断 $6 (6%)、最大总部署 $65。确保即使遇到连续黑天鹅也绝不会伤筋动骨。"
            ),
            formula_text=(
                "初始本金      = $100.00\n"
                "单笔金额区间  = $2.00 ~ $5.00\n"
                "单城敞口上限  = $12.00  (防单城市天气突变通杀)\n"
                "日亏损熔断 CB = $6.00   (触发即自动暂停开新仓)\n"
                "总部署上限    = $65.00  (常留 ≥35% 现金缓冲)"
            ),
            params_hint="可在【风控与保险箱】页面自定义并即时生效",
            pitfalls_cn=[
                "同城市同一天的多个相邻温度档位高度相关，必须合并计算城市总敞口。",
                "触发日内熔断后切忌手工反复重启强行“回本”。",
            ],
        ),
        MindmapNodeData(
            node_id="r_queue",
            title="排队撮合防假象",
            subtitle="queue_ahead + shares · 镜像买单 · 云端回放",
            category="风控 · 撮合还原",
            color=AMBER,
            parent_id="risk",
            side="RIGHT",
            depth=2,
            summary_cn=(
                "普通回测软件只要看到最新价触及挂单价就判定成交，这在实盘中是致命幻觉。"
                "本终端要求累计真实成交吃穿 `queue_ahead + shares`（前方队列与自身全部份额），"
                "支持互补合约镜像 BUY 成交（`1 - p_comp == limit_price`），并在云端通过 Data API v2 历史逐笔回放还原排队进度。"
            ),
            formula_text=(
                "挂单时: queue_ahead = book.resting_bid_size_at(limit_price)\n"
                "真实成交推进 (主合约同价 SELL 或互补合约镜像 BUY 1-p_comp):\n"
                "  queue_ahead -= trade.size\n"
                "  if queue_ahead ≤ -shares: trigger FILL_MAKER()\n"
                "云端回放: Data API v2 (created_at < ts < expires_at) 去重回放"
            ),
            params_hint="需消化 queue_ahead + shares | 支持互补镜像 BUY | 云端 Data API v2 回放",
            pitfalls_cn=[
                "只消化掉 queue_ahead 而不消化自身 shares，会在极薄成交下虚增 Maker 成交率。",
                "真正的 Alpha 往往成交率偏低，“挂上就秒成交”反而是危险的逆向选择信号！",
            ],
        ),
        MindmapNodeData(
            node_id="r_gate",
            title="四项绿灯解锁真钱",
            subtitle="min(已实现,总盈亏) > $0 · 全历史回撤 < 12%",
            category="风控 · 实盘解锁",
            color=AMBER,
            parent_id="risk",
            side="RIGHT",
            depth=2,
            summary_cn=(
                "只有当【验真与门禁】页顶部的四项核心 KPI 全部亮起绿灯（仅统计引擎一+二实盘候选策略），"
                "且本地 Windows DPAPI 私钥保险箱已完成鉴权测试时，系统才建议切换到小额实盘试水。"
                "净收益采用保守下限 `min(realized, total)`，回撤考核全历史峰值最大回撤 `all_time_max_dd`。"
            ),
            formula_text=(
                "1. settled_count        ≥ 30 笔\n"
                "2. min(realized, total) > $0.00  (已实现与总盈亏须同正)\n"
                "3. engine2_bss_samples  ≥ 30 笔  且 BSS > 0.0%\n"
                "4. all_time_max_dd      < 12.0%  (全历史峰值最大回撤)"
            ),
            params_hint="切换实盘需经过：警告弹窗 + 手动输入 LIVE 双重确认",
            pitfalls_cn=[
                "引擎三独立 $100 沙盒盈亏不计入门禁，避免做市假象掩盖方向性策略缺陷。",
                "仅看浮盈或仅看已实现都可能误判，min(realized, total) 可彻底杜绝账面美化。",
            ],
        ),
        MindmapNodeData(
            node_id="r_cloud",
            title="☁️ GitHub 云端统一账本",
            subtitle="cloud-state 单写 · API v2 回放 · 只读同步",
            category="风控 · 云端托管",
            color=CYAN,
            parent_id="risk",
            side="RIGHT",
            depth=2,
            summary_cn=(
                "支持由 GitHub Actions 定时运行无头 V2 影子终端（自动禁用引擎三与 Proxy），"
                "作为唯一写入方将 SQLite 账本与状态摘要原子发布到 `cloud-state` Release（含 SHA-256 校验），"
                "彻底避免本机与云端同时记账导致分叉。本机开启同步后自动进入只读看盘模式。"
            ),
            formula_text=(
                "单写架构: GitHub Actions (single-writer) -> Release `cloud-state`\n"
                "成交流回放: Data API v2 历史逐笔去重回放 (推进队列/结算)\n"
                "本机同步: 每 120s 拉取快照并只读锁定下单/撤单/风控参数\n"
                "急停解锁: Actions `Run workflow` 勾选 `unlock_kill_switch=true`"
            ),
            params_hint="Release Tag: cloud-state | 同步间隔 120s | 云端禁用引擎三 | 零私钥上云",
            pitfalls_cn=[
                "云端统一账本只跑影子模拟盘，绝不上传 DPAPI 私钥或开启实盘模式。",
                "触发云端日内熔断或急停后，请在 GitHub Actions 手动传入 unlock_kill_switch=true 重锚解锁。",
            ],
        ),
    ]


class MindmapNodeItem(QGraphicsItem):
    """Custom sleek rounded mindmap card with colored left accent bar."""

    _FONT_ROOT = QFont("Microsoft YaHei UI", 11, QFont.Weight.Bold)
    _FONT_BRANCH = QFont("Microsoft YaHei UI", 9, QFont.Weight.Bold)
    _FONT_LEAF = QFont("Microsoft YaHei UI", 9, QFont.Weight.DemiBold)
    _FONT_SUB = QFont("Microsoft YaHei UI", 8)

    def __init__(
        self,
        data: MindmapNodeData,
        width: float,
        height: float,
        on_select: Callable[[str], None],
        on_hover: Callable[[str | None], None],
    ) -> None:
        super().__init__()
        self.data = data
        self._w = width
        self._h = height
        self._on_select = on_select
        self._on_hover = on_hover
        self._selected = False
        self._hovered = False
        self._press_pos = QPointF()
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setZValue(10 + data.depth)

    @property
    def width(self) -> float:
        return self._w

    @property
    def height(self) -> float:
        return self._h

    def set_selected(self, selected: bool) -> None:
        if self._selected != selected:
            self._selected = selected
            self.setZValue(30 if selected else (10 + self.data.depth))
            self.update()

    def boundingRect(self) -> QRectF:
        pad = 10.0
        return QRectF(-self._w / 2 - pad, -self._h / 2 - pad, self._w + 2 * pad, self._h + 2 * pad)

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionGraphicsItem,
        widget: QWidget | None = None,
    ) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(-self._w / 2, -self._h / 2, self._w, self._h)
        accent = QColor(self.data.color)
        radius = 12.0 if self.data.depth == 0 else (10.0 if self.data.depth == 1 else 8.0)

        if self._selected:
            glow = QColor(accent)
            glow.setAlpha(65)
            painter.setPen(QPen(glow, 6.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(rect.adjusted(-2, -2, 2, 2), radius + 2, radius + 2)
        elif self._hovered:
            glow = QColor(accent)
            glow.setAlpha(35)
            painter.setPen(QPen(glow, 4.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(rect.adjusted(-1, -1, 1, 1), radius + 1, radius + 1)

        if self.data.depth == 0:
            bg = QColor("#122238") if self._selected else QColor("#0F1B2D")
        elif self.data.depth == 1:
            bg = QColor(BG_ELEVATED) if (self._selected or self._hovered) else QColor("#131C2B")
        else:
            bg = QColor("#1C273A") if self._selected else (QColor(BG_ELEVATED) if self._hovered else QColor(BG_CARD))

        border_color = accent if self._selected else (accent.lighter(115) if self._hovered else QColor(BORDER))
        border_width = 2.0 if self._selected else (1.5 if self._hovered else 1.1)

        painter.setPen(QPen(border_color, border_width))
        painter.setBrush(QBrush(bg))
        painter.drawRoundedRect(rect, radius, radius)

        clip_path = QPainterPath()
        clip_path.addRoundedRect(rect, radius, radius)
        painter.save()
        painter.setClipPath(clip_path)
        bar_w = 7.0 if self.data.depth == 0 else (6.0 if self.data.depth == 1 else 4.5)
        painter.fillRect(QRectF(rect.left(), rect.top(), bar_w, rect.height()), accent)
        painter.restore()

        text_left = rect.left() + bar_w + 11.0
        text_width = rect.width() - bar_w - 20.0

        if self.data.depth == 0:
            painter.setFont(self._FONT_ROOT)
            painter.setPen(QColor(TEXT_PRIMARY))
            painter.drawText(
                QRectF(text_left, rect.top() + 12, text_width, rect.height() - 24),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                f"{self.data.title}\n{self.data.subtitle}",
            )
        else:
            painter.setFont(self._FONT_BRANCH if self.data.depth == 1 else self._FONT_LEAF)
            painter.setPen(QColor(TEXT_PRIMARY))
            title_rect = QRectF(text_left, rect.top() + 7, text_width, 22 if self.data.depth == 1 else 20)
            painter.drawText(
                title_rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                self.data.title,
            )
            painter.setFont(self._FONT_SUB)
            painter.setPen(QColor(TEXT_MUTED))
            sub_rect = QRectF(text_left, title_rect.bottom() + 1, text_width, rect.bottom() - title_rect.bottom() - 6)
            painter.drawText(
                sub_rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap,
                self.data.subtitle,
            )

    def hoverEnterEvent(self, event) -> None:  # noqa: ANN001
        self._hovered = True
        self._on_hover(self.data.node_id)
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event) -> None:  # noqa: ANN001
        self._hovered = False
        self._on_hover(None)
        self.update()
        super().hoverLeaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: ANN001
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.scenePos()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: ANN001
        if event.button() == Qt.MouseButton.LeftButton:
            if (event.scenePos() - self._press_pos).manhattanLength() < 8.0:
                self._on_select(self.data.node_id)
            event.accept()
            return
        super().mouseReleaseEvent(event)


def _create_dot_grid_brush(grid: int = 32) -> QBrush:
    """Create a cached 32x32 dotted background tile brush."""
    tile = QPixmap(grid, grid)
    tile.fill(QColor(BG_ROOT))
    p = QPainter(tile)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#1A2333"))
    p.drawEllipse(QPointF(grid / 2.0, grid / 2.0), 1.0, 1.0)
    p.end()
    return QBrush(tile)


class MindmapGraphicsView(QGraphicsView):
    """Smooth zoomed QGraphicsView centered on cursor with click-drag pan."""

    MIN_SCALE = 0.35
    MAX_SCALE = 2.40

    def __init__(self, scene: QGraphicsScene, parent: QWidget | None = None) -> None:
        super().__init__(scene, parent)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet(f"background: {BG_ROOT}; border: none;")
        self.setBackgroundBrush(_create_dot_grid_brush(32))
        self.setCacheMode(QGraphicsView.CacheModeFlag.CacheBackground)

    def current_zoom(self) -> float:
        return self.transform().m11()

    def zoom_by(self, factor: float) -> None:
        cur = self.current_zoom()
        target = max(self.MIN_SCALE, min(self.MAX_SCALE, cur * factor))
        if cur > 0:
            ratio = target / cur
            self.scale(ratio, ratio)

    def wheelEvent(self, event: QWheelEvent) -> None:
        angle = event.angleDelta().y()
        if angle != 0:
            self.zoom_by(1.14 if angle > 0 else 1.0 / 1.14)
            event.accept()
            return
        super().wheelEvent(event)


class StrategyMindmapWidget(QWidget):
    """Interactive native-Qt strategy architecture mindmap with formula inspector."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._nodes_data: list[MindmapNodeData] = _build_strategy_nodes()
        self._node_map: dict[str, MindmapNodeData] = {n.node_id: n for n in self._nodes_data}
        self._items: dict[str, MindmapNodeItem] = {}
        self._edges: list[tuple[str, str, str, QGraphicsPathItem]] = []
        self._selected_id: str = "root"
        self._hovered_id: str | None = None
        self._fitted_once = False

        self._build_ui()
        self._populate_scene()
        self._select_node("root")

    def _build_ui(self) -> None:
        root_layout = QHBoxLayout(self)
        root_layout.setContentsMargins(14, 14, 14, 14)
        root_layout.setSpacing(14)

        # ── Left Canvas Area ──────────────────────────────────────────────
        canvas_card = QFrame()
        canvas_card.setObjectName("MindmapCanvasCard")
        canvas_card.setStyleSheet(
            f"#MindmapCanvasCard {{ background: {BG_ROOT}; border: 1px solid {BORDER}; border-radius: 12px; }}"
        )
        canvas_layout = QVBoxLayout(canvas_card)
        canvas_layout.setContentsMargins(0, 0, 0, 0)
        canvas_layout.setSpacing(0)

        toolbar = QFrame()
        toolbar.setStyleSheet(
            f"background: {BG_CARD}; border-bottom: 1px solid {BORDER}; "
            "border-top-left-radius: 12px; border-top-right-radius: 12px;"
        )
        tb_layout = QHBoxLayout(toolbar)
        tb_layout.setContentsMargins(14, 10, 14, 10)
        tb_layout.setSpacing(8)

        title_lbl = QLabel("策略思维导图")
        title_lbl.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 14px; font-weight: 700; border: none;")
        hint_lbl = QLabel("滚轮缩放 · 拖拽 · 点击查看公式")
        hint_lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px; border: none; margin-left: 4px;")
        tb_layout.addWidget(title_lbl)
        tb_layout.addWidget(hint_lbl)
        tb_layout.addStretch(1)

        btn_style = (
            f"QPushButton {{ background: {BG_ELEVATED}; color: {TEXT_PRIMARY}; "
            f"border: 1px solid {BORDER}; border-radius: 6px; padding: 4px 10px; font-size: 11.5px; }}"
            f"QPushButton:hover {{ border-color: {CYAN}; color: {CYAN}; }}"
        )
        for text, slot in [
            ("适应视图", self.fit_view),
            ("放大", self._zoom_in),
            ("缩小", self._zoom_out),
            ("重置布局", self._reset_layout),
        ]:
            btn = QPushButton(text)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(btn_style)
            btn.clicked.connect(slot)
            tb_layout.addWidget(btn)

        canvas_layout.addWidget(toolbar)

        self._scene = QGraphicsScene(self)
        self._view = MindmapGraphicsView(self._scene, canvas_card)
        canvas_layout.addWidget(self._view, 1)

        legend = QFrame()
        legend.setStyleSheet(
            f"background: {BG_CARD}; border-top: 1px solid {BORDER}; "
            "border-bottom-left-radius: 12px; border-bottom-right-radius: 12px;"
        )
        leg_layout = QHBoxLayout(legend)
        leg_layout.setContentsMargins(12, 7, 12, 7)
        leg_layout.setSpacing(12)
        for label, color in [
            ("总览", CYAN),
            ("引擎一 METAR", GREEN),
            ("引擎二 Maker", CYAN),
            ("引擎三 沙盒", PURPLE),
            ("风控与门禁", AMBER),
        ]:
            chip = QLabel(f"● {label}")
            chip.setStyleSheet(f"color: {color}; font-size: 11px; font-weight: 600; border: none;")
            leg_layout.addWidget(chip)
        leg_layout.addStretch(1)
        count_lbl = QLabel(f"{len(self._nodes_data)} 节点")
        count_lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px; border: none;")
        leg_layout.addWidget(count_lbl)
        canvas_layout.addWidget(legend)

        root_layout.addWidget(canvas_card, 1)

        # ── Right Inspector Panel (~320px) ────────────────────────────────
        inspector = QFrame()
        inspector.setFixedWidth(320)
        inspector.setObjectName("MindmapInspector")
        inspector.setStyleSheet(
            f"#MindmapInspector {{ background: {BG_CARD}; border: 1px solid {BORDER}; border-radius: 12px; }}"
        )
        insp_outer = QVBoxLayout(inspector)
        insp_outer.setContentsMargins(0, 0, 0, 0)
        insp_outer.setSpacing(0)

        insp_hdr = QLabel("节点详情检查器")
        insp_hdr.setStyleSheet(
            f"color: {TEXT_MUTED}; font-size: 11px; font-weight: 700; letter-spacing: 0.8px; "
            f"padding: 12px 16px; border-bottom: 1px solid {BORDER};"
        )
        insp_outer.addWidget(insp_hdr)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet("background: transparent; border: none;")

        content = QWidget()
        content.setStyleSheet("background: transparent;")
        cl = QVBoxLayout(content)
        cl.setContentsMargins(16, 16, 16, 18)
        cl.setSpacing(12)

        self._insp_pill = QLabel("")
        self._insp_pill.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        cl.addWidget(self._insp_pill)

        self._insp_title = QLabel("")
        self._insp_title.setWordWrap(True)
        self._insp_title.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 17px; font-weight: 700;")
        cl.addWidget(self._insp_title)

        self._insp_sub = QLabel("")
        self._insp_sub.setWordWrap(True)
        self._insp_sub.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 12px; margin-bottom: 2px;")
        cl.addWidget(self._insp_sub)

        cl.addWidget(self._make_section_label("白话逻辑解释"))
        self._insp_summary = QLabel("")
        self._insp_summary.setWordWrap(True)
        self._insp_summary.setStyleSheet(
            f"background: {BG_ELEVATED}; color: {TEXT_PRIMARY}; border: 1px solid {BORDER}; "
            "border-radius: 8px; padding: 10px 12px; font-size: 12.5px; line-height: 1.5;"
        )
        cl.addWidget(self._insp_summary)

        cl.addWidget(self._make_section_label("精确公式 / 判定规则"))
        self._insp_formula = QLabel("")
        self._insp_formula.setWordWrap(True)
        self._insp_formula.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._insp_formula.setStyleSheet(
            f"background: #070B12; color: {GREEN}; border: 1px solid #1E2D3D; "
            "border-radius: 8px; padding: 11px 12px; "
            "font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 11.5px;"
        )
        cl.addWidget(self._insp_formula)

        cl.addWidget(self._make_section_label("关键参数与映射"))
        self._insp_params = QLabel("")
        self._insp_params.setWordWrap(True)
        self._insp_params.setStyleSheet(
            f"background: {BG_ELEVATED}; color: {CYAN}; border: 1px solid {BORDER}; "
            "border-radius: 8px; padding: 8px 11px; font-size: 11.5px;"
        )
        cl.addWidget(self._insp_params)

        cl.addWidget(self._make_section_label("实盘避坑清单"))
        self._insp_pitfalls_box = QFrame()
        self._insp_pitfalls_box.setStyleSheet(
            f"background: rgba(245, 158, 11, 0.08); border: 1px solid rgba(245, 158, 11, 0.30); "
            "border-radius: 8px;"
        )
        self._insp_pitfalls_layout = QVBoxLayout(self._insp_pitfalls_box)
        self._insp_pitfalls_layout.setContentsMargins(11, 10, 11, 10)
        self._insp_pitfalls_layout.setSpacing(6)
        cl.addWidget(self._insp_pitfalls_box)

        cl.addStretch(1)
        scroll.setWidget(content)
        insp_outer.addWidget(scroll, 1)
        root_layout.addWidget(inspector)

    def _zoom_in(self) -> None:
        self._view.zoom_by(1.22)

    def _zoom_out(self) -> None:
        self._view.zoom_by(1.0 / 1.22)

    @staticmethod
    def _make_section_label(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px; font-weight: 700; margin-top: 2px;")
        return lbl

    def _populate_scene(self) -> None:
        self._scene.clear()
        self._items.clear()
        self._edges.clear()

        positions: dict[str, QPointF] = {
            "root": QPointF(0, 0),
        }

        branch_groups = [
            ("e1", "LEFT", -220.0),
            ("e3", "LEFT", 220.0),
            ("e2", "RIGHT", -225.0),
            ("risk", "RIGHT", 225.0),
        ]

        leaf_step_y = 76.0
        branch_x = 315.0
        leaf_x = 650.0

        for branch_id, side, center_y in branch_groups:
            sign = -1.0 if side == "LEFT" else 1.0
            positions[branch_id] = QPointF(sign * branch_x, center_y)
            leaves = [n for n in self._nodes_data if n.parent_id == branch_id]
            total_span = (len(leaves) - 1) * leaf_step_y
            start_y = center_y - total_span / 2.0
            for idx, leaf in enumerate(leaves):
                positions[leaf.node_id] = QPointF(sign * leaf_x, start_y + idx * leaf_step_y)

        for node in self._nodes_data:
            if node.depth == 0:
                w, h = 230.0, 92.0
            elif node.depth == 1:
                w, h = 248.0, 62.0
            else:
                w, h = 234.0, 56.0
            item = MindmapNodeItem(node, w, h, self._select_node, self._on_hover_node)
            item.setPos(positions[node.node_id])
            self._scene.addItem(item)
            self._items[node.node_id] = item

        for node in self._nodes_data:
            if not node.parent_id:
                continue
            parent_item = self._items[node.parent_id]
            child_item = self._items[node.node_id]
            path = self._build_bezier(parent_item, child_item, node.side)
            edge_item = QGraphicsPathItem(path)
            edge_item.setZValue(1)
            self._scene.addItem(edge_item)
            self._edges.append((node.parent_id, node.node_id, node.color, edge_item))

        self._refresh_edge_styles()
        rect = self._scene.itemsBoundingRect().adjusted(-90, -80, 90, 80)
        self._scene.setSceneRect(rect)

    @staticmethod
    def _build_bezier(parent: MindmapNodeItem, child: MindmapNodeItem, side: str) -> QPainterPath:
        pp = parent.pos()
        cp = child.pos()
        if side == "LEFT":
            p0 = QPointF(pp.x() - parent.width / 2, pp.y())
            p3 = QPointF(cp.x() + child.width / 2, cp.y())
        else:
            p0 = QPointF(pp.x() + parent.width / 2, pp.y())
            p3 = QPointF(cp.x() - child.width / 2, cp.y())
        dx = (p3.x() - p0.x()) * 0.52
        c1 = QPointF(p0.x() + dx, p0.y())
        c2 = QPointF(p3.x() - dx, p3.y())
        path = QPainterPath(p0)
        path.cubicTo(c1, c2, p3)
        return path

    def _refresh_edge_styles(self) -> None:
        active = {self._selected_id}
        if self._hovered_id:
            active.add(self._hovered_id)
        for p_id, c_id, color_hex, item in self._edges:
            is_hi = (p_id in active) or (c_id in active)
            c = QColor(color_hex)
            c.setAlpha(230 if is_hi else 95)
            width = 3.0 if is_hi else 1.8
            pen = QPen(c, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            item.setPen(pen)
            item.setZValue(5 if is_hi else 1)

    def _on_hover_node(self, node_id: str | None) -> None:
        self._hovered_id = node_id
        self._refresh_edge_styles()

    def _select_node(self, node_id: str) -> None:
        if node_id not in self._node_map:
            return
        self._selected_id = node_id
        for nid, item in self._items.items():
            item.set_selected(nid == node_id)
        self._refresh_edge_styles()
        self._update_inspector(self._node_map[node_id])

    def _update_inspector(self, node: MindmapNodeData) -> None:
        accent = QColor(node.color)
        self._insp_pill.setText(f"  {node.category}  ")
        self._insp_pill.setStyleSheet(
            f"background: rgba({accent.red()}, {accent.green()}, {accent.blue()}, 0.16); "
            f"color: {node.color}; border: 1px solid rgba({accent.red()}, {accent.green()}, {accent.blue()}, 0.45); "
            "border-radius: 10px; padding: 3px 6px; font-size: 11px; font-weight: 700;"
        )
        self._insp_title.setText(node.title)
        self._insp_sub.setText(node.subtitle)
        self._insp_summary.setText(node.summary_cn)
        self._insp_formula.setText(node.formula_text)
        self._insp_formula.setStyleSheet(
            f"background: #070B12; color: {node.color}; border: 1px solid #1E2D3D; "
            "border-radius: 8px; padding: 11px 12px; "
            "font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 11.5px;"
        )
        self._insp_params.setText(node.params_hint)

        while self._insp_pitfalls_layout.count():
            child = self._insp_pitfalls_layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
        for tip in node.pitfalls_cn:
            lbl = QLabel(f"⚠  {tip}")
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"color: {AMBER if node.color != RED else RED}; font-size: 11.5px; border: none;")
            self._insp_pitfalls_layout.addWidget(lbl)

    def fit_view(self) -> None:
        rect = self._scene.itemsBoundingRect().adjusted(-55, -55, 55, 55)
        self._view.fitInView(rect, Qt.AspectRatioMode.KeepAspectRatio)

    def _reset_layout(self) -> None:
        self._populate_scene()
        self._select_node("root")
        self.fit_view()

    def showEvent(self, event) -> None:  # noqa: ANN001
        super().showEvent(event)
        if not self._fitted_once:
            self._fitted_once = True
            QTimer.singleShot(0, self.fit_view)
