# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 wioaa. 完整条款见 LICENSE。

"""整理策略与规划器：把「碎片报告」变成「一串可执行的文件搬迁」。

**两个正交的维度**——这是 2.0.0I 的核心改动：

* :class:`Strategy` 回答"往哪搬、怎么搬"，只管落点与顺序；
* :class:`Intensity` 回答"动多大一片"，只管**选哪些文件**。

旧版把两件事绑死在策略里：``COALESCE`` 只能作用于碎片文件，想动全部文件
就必须换成 ``COMPACT``，而换策略会顺手把落点方向也改掉。于是"我想更彻底
一点"这个需求没有任何入口 —— 用户只能猜，猜错就是几小时的重排。

===================  ==========================================  ==================
策略                 顺序                                        目标落点
===================  ==========================================  ==================
``COALESCE``         按「可回收碎片量」降序                      卷首方向 first-fit
``COMPACT``          按当前起始 LCN 升序                         卷首方向 first-fit
``RELOCATE_TAIL``    按「可回收碎片量」降序                      卷尾方向 first-fit
``RECLAIM``          与目标区相交的全部文件，按距目标区远端升序  目标区另一侧
``ANALYZE_ONLY``     不产生任何 op                                —
===================  ==========================================  ==================

强度档位（:func:`select_files`）::

    FAST      碎片收益前 20%（≤500 个）
    STANDARD  全部碎片文件                ← 默认
    DEEP      碎片文件 + 不足 1 MiB 的零散小文件
    THOROUGH  全部文件，无下限
    EXTREME   只动大文件（默认 ≥256 MiB），按体积降序

``RECLAIM`` 是**约束式**任务，跟其它模式都不一样：不是"尽量搬得好一点"，
而是"这几块必须空出来"。所以它**不受强度档位影响** —— 挡路的文件必须全
搬走，不能因为选了"快速"就只搬 20%。宁可放弃也不给出一个"大概腾出了"
的结果，因为用户是按这个数字去规划下一步的（装虚拟机、拷大文件）。
"""

from __future__ import annotations

import bisect
from typing import Iterable, Sequence

from ..contract.enums import FreeSpaceSide, Intensity, Strategy
from ..contract.models import Extent, FragReport, JobParams, MoveOp, Plan
from .alloc import FreeSpaceMap, IntervalSet
from .control import CANCEL_CHECK_EVERY, CancelCheck, check_cancel
from .errors import PlanningCancelled

__all__ = [
    "build_plan",
    "select_files",
    "order_files",
    "validate_plan",
    "FAST_RATIO",
    "FAST_MAX_FILES",
    "DEEP_SMALL_FILE_MIB",
    "CANCEL_CHECK_EVERY",
]

#: 「快速」档只做收益最好的这一比例。20% 是按"少数文件占掉大部分碎片收益"
#: 的经验定的：再小就变成随机挑，再大就跟标准档没区别了。
FAST_RATIO = 0.2

#: 「快速」档的文件数上限。纯比例在几十万文件的卷上会挑出几万个，
#: 那已经不是"快速"了。500 个是"十几分钟内能跑完"的量级。
FAST_MAX_FILES = 500

#: 「深度」档额外纳入的"零散小文件"上限。这类文件单个搬没收益，但它们
#: 散在卷首会把连续空间切成小洞，成批归位才划算。
DEEP_SMALL_FILE_MIB = 1


def _frag_benefit(f) -> float:
    """可回收碎片量：搬走这个文件大概能消掉多少"段间空隙"。"""
    return (f.run_count - 1) * (f.total_blocks / max(1, f.run_count))


def select_files(
    report: FragReport,
    strategy: Strategy,
    file_ids: Sequence[str] = (),
    intensity: Intensity = Intensity.STANDARD,
    params: JobParams | None = None,
) -> tuple[list, tuple[str, ...]]:
    """按强度挑文件。返回 ``(文件列表, 未找到的 id 列表)``。

    ``strategy`` 只用来识别两种特殊情况：``ANALYZE_ONLY`` 不选任何文件，
    ``RECLAIM`` 不看强度（约束式，挡路的必须全搬）。其余模式下**筛选完全
    由 ``intensity`` 决定**，这正是这次解耦的目的。
    """
    wanted = tuple(dict.fromkeys(file_ids))
    missing: tuple[str, ...] = ()
    if wanted:
        index = {f.file_id: f for f in report.files}
        missing = tuple(fid for fid in wanted if fid not in index)
        pool = [index[fid] for fid in wanted if fid in index]
    else:
        pool = list(report.files)

    if strategy is Strategy.ANALYZE_ONLY:
        return [], missing
    if strategy is Strategy.RECLAIM:
        # 约束式：要腾出的区间必须真的空出来，挑三拣四就会给出假结果。
        return pool, missing

    params = params or JobParams()
    block_size = max(1, report.geometry.block_size)

    if intensity is Intensity.FAST:
        frags = [f for f in pool if f.is_fragmented]
        frags.sort(key=lambda f: (-_frag_benefit(f), f.file_id))
        # 至少留一个：碎片文件只有一个时"前 20%"不该算成 0 个 —— 用户点
        # 快速是想"做一点"，不是想"什么都不做"。
        keep = max(1, min(FAST_MAX_FILES, round(len(frags) * FAST_RATIO)))
        return frags[:keep], missing

    if intensity is Intensity.STANDARD:
        return [f for f in pool if f.is_fragmented], missing

    if intensity is Intensity.DEEP:
        limit = DEEP_SMALL_FILE_MIB * 1024 * 1024
        return [
            f for f in pool if f.is_fragmented or f.total_blocks * block_size < limit
        ], missing

    if intensity is Intensity.THOROUGH:
        return pool, missing

    # EXTREME：体积维度切最大的一批。不叠加"必须碎片"——极端档要的是
    # "把占了半盘的大文件一次性归位"，哪怕它本来是一整段连续的。
    limit = max(1, params.extreme_min_mib) * 1024 * 1024
    return [f for f in pool if f.total_blocks * block_size >= limit], missing


def order_files(
    files: Iterable, strategy: Strategy, intensity: Intensity = Intensity.STANDARD
) -> list:
    """排序决定"先搬谁"，直接影响能否腾出空间给后面的文件。"""
    items = list(files)
    if intensity is Intensity.EXTREME:
        # 最大的先搬：它最难找落点，先放下去才不会最后剩一块没人能用的空洞。
        return sorted(items, key=lambda f: (-f.total_blocks, f.file_id))
    if strategy is Strategy.COMPACT:
        # 从低地址往高地址推进，每次腾出的空洞正好接着用
        return sorted(items, key=lambda f: (min(e.start for e in f.extents), f.file_id))
    # 碎片收益大的先做：腾出的连续空间最多，后续 op 更容易放下
    return sorted(items, key=lambda f: (-_frag_benefit(f), f.file_id))


def build_plan(
    job_id: str,
    strategy: Strategy,
    report: FragReport,
    *,
    file_ids: Sequence[str] = (),
    params: JobParams | None = None,
    cancel: CancelCheck | None = None,
) -> Plan:
    """生成执行计划。**不抛异常**——不可行时返回 ``feasible=False`` 并带原因。

    唯一的例外是取消：``cancel()`` 返回真时抛 :class:`PlanningCancelled`。
    取消不是"计划不可行"，把它伪装成一份空计划会让界面显示"没有需要整理的
    文件"，用户会以为盘很健康。
    """
    params = params or JobParams()
    geometry = report.geometry

    if strategy is Strategy.ANALYZE_ONLY:
        return Plan(
            job_id=job_id,
            strategy=strategy,
            ops=(),
            feasible=True,
            notes=("只分析模式：不产生任何写入操作",),
        )

    if strategy is Strategy.RECLAIM:
        return _build_reclaim_plan(job_id, report, params, file_ids, cancel=cancel)

    if strategy is Strategy.PACK_TAIL:
        return _build_pack_tail_plan(job_id, report, params, file_ids, cancel=cancel)

    selected, missing = select_files(
        report, strategy, file_ids, intensity=params.intensity, params=params
    )
    notes: list[str] = []
    if missing and selected:
        # 部分失效是很常见的：用户选完文件、点了开始，中间文件被删掉/改名。
        # 只跳过并说清楚，不要整单拒绝 —— 但也不能一声不吭。
        notes.append(
            f"{len(missing)} 个指定文件已不在本次扫描结果里（可能被删除或改名），已跳过"
        )
    if not selected:
        why = (
            f"指定的 {len(missing)} 个文件在扫描结果中不存在"
            if missing and not selected
            else _empty_reason(report, params)
        )
        return Plan(
            job_id=job_id,
            strategy=strategy,
            ops=(),
            feasible=not (missing and not selected),
            reasons=((why,) if missing and not selected else ()),
            notes=(why,),
        )

    ordered = order_files(selected, strategy, params.intensity)
    free = FreeSpaceMap(report.free_extents, capacity=geometry.block_count)

    # 尚未搬走的文件占的块 —— 目标区绝对不能落在这里
    blocked = IntervalSet()
    for i, f in enumerate(ordered):
        check_cancel(cancel, i)
        blocked.add_many(f.extents)

    tail_limit = geometry.block_count - max(0, params.reserve_tail_blocks)
    ops: list[MoveOp] = []
    reasons: list[str] = []
    cursor = 0

    for i, f in enumerate(ordered):
        check_cancel(cancel, i)
        # 此刻 blocked 里还包含自己的源区 —— 分配时正好把它当禁区（不能写到
        # 自己还没读完的地方），分配完再摘掉。这样不用每个文件复制一份几千
        # 个区间的 avoid 集合（那是 O(文件数 × 区间数)）。
        n = f.total_blocks
        dst = free.allocate(
            n,
            avoid=blocked,
            from_tail=(strategy is Strategy.RELOCATE_TAIL),
            max_end=tail_limit,
        )
        blocked.subtract(f.extents)
        if dst is None:
            reasons.append(
                f"{f.path}: 找不到 {n} 块（{n * geometry.block_size / 1048576:.1f} MiB）"
                f"的连续空闲区，跳过"
            )
            continue

        ops.append(
            MoveOp(
                op_id=cursor,
                file_id=f.file_id,
                path=f.path,
                src_extents=tuple(f.extents),
                dst_start=dst,
                verify=params.verify,
            )
        )
        cursor += 1
        # 搬走后源区变为空闲，后续 op 可以复用（这就是 requires_serial 的来源）
        free.release(f.extents)

    if missing:
        notes.append(f"忽略了 {len(missing)} 个不存在的文件 id")

    requires_serial = _needs_serial(ops)
    if requires_serial:
        notes.append("计划需要复用搬走腾出的空间，将以串行方式执行以保证读前写后安全")

    feasible = bool(ops)
    return Plan(
        job_id=job_id,
        strategy=strategy,
        ops=tuple(ops),
        feasible=feasible,
        reasons=tuple(reasons),
        notes=tuple(notes),
        reserved_tail=params.reserve_tail_blocks,
        requires_serial=requires_serial,
    )


# --------------------------------------------------------------------------
# 内部
# --------------------------------------------------------------------------


def _mib(blocks: int, geometry) -> str:
    return f"{blocks * geometry.block_size / 1048576:.1f} MiB"


def _empty_reason(report: FragReport, params: JobParams) -> str:
    """挑不出文件时，说清楚是**为什么**挑不出。

    "未发现碎片"对极端档是一句谎话：那时候卷里可能有一堆碎片，只是没有
    达到体积门槛的大文件。用户看到"没有需要整理的文件"会以为盘很健康，
    然后放弃这个功能 —— 必须点出是门槛挡住了，并给出下一步。
    """
    if params.intensity is Intensity.EXTREME:
        limit = max(1, params.extreme_min_mib)
        biggest = max((f.total_blocks for f in report.files), default=0)
        biggest_mib = biggest * report.geometry.block_size / 1048576
        return (
            f"极端档只动 ≥{limit} MiB 的大文件，本次扫描里最大的文件是 "
            f"{biggest_mib:.1f} MiB（共 {len(report.files)} 个）。"
            f"调低「大文件下限」，或换成「彻底」档"
        )
    return "没有需要整理的文件（未发现碎片）"


#: 压实模式下各强度档位「参与重排哪些文件」。
#:
#: 压实的强度语义与其它模式**不一样**，必须直说：其它模式回答"挑多少文件
#: 才有收益"，而压实回答"愿不愿意为了完整性付出搬运量"。
#:
#: * ``FAST``     只搬多段文件 —— 只有它们在自己的地址空间里制造空隙；
#: * ``STANDARD`` 范围内全部数据（旧行为，默认）；
#: * ``DEEP``     同 ``STANDARD``：压实没有"小文件"这个维度，多搬大文件
#:                并不更彻底，只会更慢；
#: * ``THOROUGH`` 范围内全部数据，且**落点必须紧贴**（宁可搬不动也不留空隙）；
#: * ``EXTREME``  只搬 ≥「大文件下限」的文件，同样必须紧贴。
#:
#: ``EXTREME`` 为什么也要紧贴：只把大文件挑出来、丢到前面随便一个空洞里，
#: 对压实是**负收益** —— 卷尾原来占的地方没变短（它腾出的洞又被别人填不上），
#: 白白搬了几十 GB。2.0.0K 真机实测就是这样：13 个 ≥1 GiB 的文件被塞进前面
#: 的连续空闲，卷尾一个字节都没往前推，却报出"压实完成"。要么贴上去，要么
#: 老实说放不进去。
#:
#: ``DEEP`` 与 ``STANDARD`` 等价是刻意的：与其编一个假的差异，不如让用户在
#: 说明行里看到"这两档在压实下一样"。见 ``ui/widgets/strategy_panel.py``。
_PACK_TAIL_STRICT = frozenset({Intensity.THOROUGH, Intensity.EXTREME})


def _pack_tail_pool(files: list, params: JobParams) -> list:
    """按强度档位筛出参与压实的文件。"""
    intensity = params.intensity
    if intensity is Intensity.FAST:
        return [f for f in files if f.run_count > 1]
    if intensity is Intensity.EXTREME:
        limit = max(1, params.extreme_min_mib) * 1024 * 1024
        size = max(1, params.block_size)
        return [f for f in files if f.total_blocks * size >= limit]
    # STANDARD / DEEP / THOROUGH：全部数据。THOROUGH 的差别在落点策略上。
    return files


def _build_pack_tail_plan(
    job_id: str,
    report: FragReport,
    params: JobParams,
    file_ids: Sequence[str],
    *,
    cancel: CancelCheck | None = None,
) -> Plan:
    """尾部压实：把卷尾一段内的数据紧贴卷尾重排。

    不是 ``RELOCATE_TAIL`` 的加强版，而是**另一种性质的动作**：后者只挑碎片
    文件、用 first-fit 往尾部填空档，尾部原有的连续文件一个不动，结果是
    "填了但没实"。这里不挑文件，把范围内**全部**数据按物理顺序从卷尾往前
    依次堆叠。

    算法是一条从尾向前的游标：

    * ``cursor`` 从卷尾开始，指向"数据区应该到此为止"的位置；
    * 按文件**末尾 LCN 降序**处理 —— 最靠尾的先搬，它一搬走，腾出的空间
      正好给下一个；
    * 文件已经单段且末尾正好贴着 ``cursor``，说明它就在正确位置，只需把
      ``cursor`` 前移；
    * 否则先试 ``[cursor - n, cursor)``（紧贴，压实质量最好）；
    * 紧贴放不下时**退一步**：在已压实区之前找一段最靠后的连续空闲。这一步
      是 2.0.0K 加的，原因是旧实现直接跳过 —— 大文件需要一段 n 块的连续
      空洞，而卷尾附近几乎不可能有，于是"压实只对小文件起效"；
    * 连退一步也放不下（真的没有 n 块的连续空闲）才记为搬不动。

    **为什么"退一步"是安全的**：落点仍然只从 ``FreeSpaceMap`` 里取，而
    "尚未搬走的文件"的块根本不在自由表里，所以它不可能覆盖还没读的数据。
    这一点和 ``covers`` 检查等价，只是不要求落在紧贴位置。

    **代价**是压实区内部会留下空隙。空隙量会算进 ``notes`` 并如实报出来 ——
    压实本来就是一个"尽量"的动作，留了洞还说"已压实"才是撒谎。
    """
    geometry = report.geometry
    total = geometry.block_count
    tail_limit = total - max(0, params.reserve_tail_blocks)
    span = params.pack_span_blocks or tail_limit
    span = max(1, min(int(span), max(1, tail_limit)))
    start_bound = max(0, tail_limit - span)

    wanted = tuple(dict.fromkeys(file_ids))
    missing: tuple[str, ...] = ()
    if wanted:
        index = {f.file_id: f for f in report.files}
        missing = tuple(fid for fid in wanted if fid not in index)
        pool = [index[fid] for fid in wanted if fid in index]
    else:
        pool = list(report.files)

    # 只处理与压实区间有交集的文件。跨越边界的整份纳入 —— 半份文件没法压。
    in_span = [
        f
        for f in pool
        if any(e.start < tail_limit and e.end > start_bound for e in f.extents)
    ]
    if not in_span:
        return Plan(
            job_id=job_id,
            strategy=Strategy.PACK_TAIL,
            ops=(),
            feasible=True,
            notes=(f"卷尾 {_mib(span, geometry)} 范围内没有文件，无需压实",),
        )

    # 强度筛选放在"范围内"之后：先按范围收窄，再按档位收窄，两个条件都要满足。
    selected = _pack_tail_pool(in_span, params)
    if not selected:
        skipped = len(in_span)
        return Plan(
            job_id=job_id,
            strategy=Strategy.PACK_TAIL,
            ops=(),
            feasible=True,
            notes=(
                f"卷尾 {_mib(span, geometry)} 范围内有 {skipped} 个文件，"
                f"但没有一个符合「{params.intensity.label}」档的筛选条件"
                f"（极端档只动 ≥{max(1, params.extreme_min_mib)} MiB 的文件，"
                f"快速档只动多段碎片文件）。换成「标准」档可压实全部数据",
            ),
        )

    ordered = sorted(
        selected, key=lambda f: (f.extents[-1].end, f.file_id), reverse=True
    )
    free = FreeSpaceMap(report.free_extents, capacity=total)

    ops: list[MoveOp] = []
    notes: list[str] = []
    reasons: list[str] = []
    cursor = tail_limit
    moved_blocks = 0
    already = 0
    stuck: list[str] = []
    loose = 0
    loose_sample: list[str] = []
    #: 前置落点留下的空隙。**必须按区间并集累计**：游标不前移，所以多个
    #: 落点算出来的空隙区间会互相重叠，逐个相加会算出比压实范围还大的数
    #: （2.0.0K 真机：400 GiB 的范围报出 628 GiB 空隙）。
    holes = IntervalSet()
    strict = params.intensity in _PACK_TAIL_STRICT

    if missing:
        notes.append(f"{len(missing)} 个指定文件已不在本次扫描结果里，已跳过")
    if strict:
        notes.append(
            f"「{params.intensity.label}」档要求落点紧贴已压实区，"
            f"放不进紧贴位置的整份文件不动"
        )

    for i, f in enumerate(ordered):
        check_cancel(cancel, i)
        n = f.total_blocks
        f_start = f.extents[0].start
        f_end = f.extents[-1].end

        if f.run_count == 1 and f_end == cursor:
            cursor = f_start
            already += 1
            continue

        dst = cursor - n
        if dst < start_bound:
            # 到边界了：剩下的文件放不进压实区间，就此为止。
            reasons.append(
                f"{f.path} 起共 {len(ordered) - already - len(ops)} 个文件超出压实范围"
                f"（剩余 {_mib(max(0, cursor - start_bound), geometry)} 放不下下一份）"
            )
            break

        if free.covers(dst, n):
            free.reserve(Extent(dst, n))
            free.release(f.extents)
            ops.append(
                MoveOp(
                    op_id=len(ops),
                    file_id=f.file_id,
                    path=f.path,
                    src_extents=tuple(f.extents),
                    dst_start=dst,
                    verify=params.verify,
                )
            )
            moved_blocks += n
            cursor = dst
            continue

        # 紧贴放不下。多见于大文件：它要一段 n 块的**连续**空闲，而紧贴
        # cursor 的那一段被前面的文件占着（那些文件按顺序还没轮到）。
        # 旧实现在这里直接跳过，于是大文件永远搬不动 —— 表现为"压实只对
        # 小文件起效"。退一步：在 [start_bound, cursor) 里找最靠后的连续空闲。
        if not strict:
            fallback = free.allocate(
                n, from_tail=True, min_start=start_bound, max_end=cursor
            )
            if fallback is not None:
                gap = cursor - (fallback + n)
                if gap > 0:
                    holes.add(Extent(fallback + n, gap))
                loose += 1
                if len(loose_sample) < 3:
                    loose_sample.append(f.path)
                free.release(f.extents)
                ops.append(
                    MoveOp(
                        op_id=len(ops),
                        file_id=f.file_id,
                        path=f.path,
                        src_extents=tuple(f.extents),
                        dst_start=fallback,
                        verify=params.verify,
                    )
                )
                moved_blocks += n
                # **游标不前移**：fallback 可能远在更前面，把游标拉过去会让
                # 中间所有数据失去"往尾部聚"的约束，压实就退化成乱搬。
                # 那块空隙留给后面更小的文件去填（它们优先紧贴 cursor）。
                continue

        # 走到这里说明：紧贴放不下，且（严格档或）连退一步也没找到 n 块的
        # 连续空闲。当作它已就位，游标退到它前面继续。
        stuck.append(f.path)
        cursor = min(cursor, f_start)
        continue

    hole_blocks = sum(e.length for e in holes)
    packed = tail_limit - cursor

    if already:
        notes.append(f"{already} 个文件已经贴着卷尾，不需要动")
    if loose:
        notes.append(
            f"{loose} 个文件放不进紧贴位置（多为大文件，紧贴段被尚未搬走的数据占着），"
            f"已改为落在前面最近的连续空闲里（例如 {loose_sample[0]}）；"
            f"压实区内部因此留下约 {_mib(hole_blocks, geometry)} 空隙"
        )
    if stuck:
        hint = "。本档要求落点必须紧贴，放不进就不动"
        if params.intensity is Intensity.EXTREME:
            hint = (
                "。本档只搬大文件且要求紧贴；换成「标准」档可以让它们落到"
                "前面的连续空闲里（会留下空隙，但至少能把卷尾腾松）"
            )
        notes.append(
            f"{len(stuck)} 个文件放不进紧贴位置，按要求没有动它们（例如 {stuck[0]}）{hint}"
        )
    if ops and packed > 0:
        notes.append(
            f"压实后 {cursor}~{tail_limit} 共 {_mib(packed, geometry)} 是连续数据段，"
            f"其前方为连续空闲"
            + (f"（段内另有约 {_mib(hole_blocks, geometry)} 空隙）" if hole_blocks else "")
        )
    elif ops:
        # 有落位、但没有一个是紧贴的：卷尾那段长度一点没变。旧文案在这里
        # 报「紧密段 0.0 MiB，其前方为连续空闲」，读起来像成功了。
        notes.append(
            f"共落位 {len(ops)} 个文件，但没有一个落在紧贴位置，"
            f"卷尾连续数据段的长度没有变化 —— 这不算压实"
        )
    if ops and cursor > start_bound:
        notes.append(f"压实范围还剩 {_mib(cursor - start_bound, geometry)} 未能搬空")
    if not ops:
        if stuck:
            notes.append(
                "本次没有产生任何搬迁：范围内被选中的文件都放不进紧贴位置。"
                "压实只有数据真的贴上去才有意义，换档位或调整压实范围再试"
            )
        else:
            notes.append("卷尾数据已经在最靠尾的位置，没有可压实的部分")

    # 压实天然是"后者搬进前者腾出的位置"：最靠尾的文件一搬走，它的原址
    # 立刻成为下一个的落点。所以目标区踩到别的 op 的源区是**正常**的，
    # 前提是严格按 op 顺序执行 —— 这正是 requires_serial 的含义。
    requires_serial = _needs_serial(ops)
    if requires_serial:
        notes.append("压实需要复用前一个文件腾出的位置，将以串行方式执行")

    return Plan(
        job_id=job_id,
        strategy=Strategy.PACK_TAIL,
        ops=tuple(ops),
        feasible=True,
        reasons=tuple(reasons),
        notes=tuple(notes),
        reserved_tail=params.reserve_tail_blocks,
        requires_serial=requires_serial,
    )


def _free_gaps(occupied: IntervalSet, total: int) -> list[tuple[int, int]]:
    """``[0, total)`` 减去 ``occupied`` 之后的连续空档，升序。

    "可用空间整理"要落在一段**完全不含搬不动的东西**的区间里，所以先把
    这些禁区之间的空隙列出来，再从空隙里挑 —— 直接在原始目标区上纠结
    "往哪让一点"会漏掉让开以后又撞上下一个禁区的情况（``$MFT`` 后面
    紧跟着 ``$LogFile`` 就是最常见的组合）。
    """
    gaps: list[tuple[int, int]] = []
    cursor = 0
    for e in occupied:
        s = max(0, e.start)
        t = min(total, e.end)
        if t <= cursor:
            continue
        if s > cursor:
            gaps.append((cursor, s))
        cursor = max(cursor, t)
    if cursor < total:
        gaps.append((cursor, total))
    return gaps


def _pick_target(
    total: int,
    need: int,
    side: FreeSpaceSide,
    protected: IntervalSet,
    avoid: bool,
) -> tuple[Extent | None, str]:
    """决定目标区到底落在哪。返回 ``(区间, 不可行原因)``。

    贴边（``avoid=False``）与让开（``avoid=True``）不是"严格/宽松"的关系，
    而是两种不同的承诺：前者是"必须正好在卷首前 N 块"，后者是"卷这一侧
    给我一段 N 块的连续空闲"。默认给后者，因为 NTFS 把元文件钉死在低地址，
    贴边在真实卷上必然失败 —— 一个永远报错的功能等于没有。
    """
    if not avoid:
        start = 0 if side is FreeSpaceSide.HEAD else total - need
        target = Extent(start, need)
        hit = protected.overlap_range(target.start, target.end)
        if hit:
            used = sum(e.length for e in hit)
            return None, (
                f"{side.label}这 {need} 块里有 {used} 块是搬不动的系统数据"
                f"（元文件 / 页面文件 / 系统目录），无法完全腾空。"
                f"可改用「自动避开受保护区」，或把目标改到另一侧"
            )
        return target, ""

    gaps = _free_gaps(protected, total)
    if side is FreeSpaceSide.HEAD:
        for s, e in gaps:
            if e - s >= need:
                return Extent(s, need), ""
    else:
        for s, e in reversed(gaps):
            if e - s >= need:
                return Extent(e - need, need), ""
    widest = max((e - s for s, e in gaps), default=0)
    return None, (
        f"{side.label}侧最大可腾空的连续区间只有 {widest} 块，"
        f"不够要求的 {need} 块（差 {need - widest} 块）。"
        f"请调小要腾出的空间，或改到另一侧"
    )


def _files_touching(files: Iterable, target: Extent) -> list:
    """与目标区有任何重叠的文件。``extents`` 升序，所以只看首尾就够排掉绝大多数。"""
    out = []
    for f in files:
        if not f.extents:
            continue
        if f.extents[-1].end <= target.start or f.extents[0].start >= target.end:
            continue
        out.append(f)
    return out


def _build_reclaim_plan(
    job_id: str,
    report: FragReport,
    params: JobParams,
    file_ids: Sequence[str],
    *,
    cancel: CancelCheck | None = None,
) -> Plan:
    """「可用空间整理」：把目标区里挡路的文件全部搬出去，让该区变成连续空闲。

    与其它策略最大的区别是**判据**：这里不存在"尽力而为"。要么目标区最后
    确实全空，要么整单不可行并说清差多少。理由很实际 —— 用户拿这个结果去
    装虚拟机/拷镜像，一个"差不多空了"的结果会让他下一次操作直接失败。
    """
    geometry = report.geometry
    total = geometry.block_count
    need = params.reclaim_blocks
    side = params.reclaim_at
    notes: list[str] = []

    def infeasible(why: str, reasons: Sequence[str] = ()) -> Plan:
        return Plan(
            job_id=job_id,
            strategy=Strategy.RECLAIM,
            ops=(),
            feasible=False,
            reasons=tuple(reasons) or (why,),
            notes=tuple(notes),
        )

    if need <= 0:
        return infeasible("「可用空间整理」需要先指定要腾出多少空间，当前为 0")
    if need > total:
        return infeasible(
            f"要腾出的 {_mib(need, geometry)} 超过卷总容量 {_mib(total, geometry)}"
        )
    if file_ids:
        # 目标区腾空必须搬走所有挡路的文件，和"只动这几个"天然冲突。
        # 不拒绝，但必须说清楚，否则用户会以为手动勾选生效了。
        notes.append("可用空间整理按目标区选文件，忽略手动勾选的文件范围")

    protected = IntervalSet(report.protected_extents)
    target, why = _pick_target(total, need, side, protected, params.reclaim_avoid_protected)
    if target is None:
        return infeasible(why)

    offset = target.start if side is FreeSpaceSide.HEAD else total - target.end
    if offset:
        # 说清楚"为什么没贴着边"：用户要的是"卷尾那块空地"，拿到的却是
        # 往前的一段，必须解释，否则他会以为功能算错了。
        notes.append(
            f"{side.label}方向最近 {offset} 块内有搬不动的系统数据（元文件/页面文件），"
            f"目标区已向卷内让开，实际落在 {target.start}–{target.end} 块"
        )
    notes.append(
        f"目标区：{side.label} {target.start}–{target.end}（{_mib(need, geometry)}）"
    )

    blockers = _files_touching(report.files, target)
    if not blockers:
        notes.append("目标区当前已经全部是空闲空间，不需要搬运任何数据")
        return Plan(
            job_id=job_id,
            strategy=Strategy.RECLAIM,
            ops=(),
            feasible=True,
            notes=tuple(notes),
            reclaim_extent=target,
        )

    # 落点必须在目标区之外，而且按方向"往另一头堆"：腾出卷首就该把文件
    # 往后放，否则刚搬出去的文件又贴着目标区，下次整理还得再搬一遍。
    if side is FreeSpaceSide.HEAD:
        min_start, max_end, from_tail = target.end, None, True
    else:
        min_start, max_end, from_tail = 0, target.start, False

    # 目标区外到底有多少空闲能装：注意**不能用** free.total_blocks，
    # 目标区内的空闲虽然存在，但一旦拿来落点就等于目标区没腾干净。
    outside_free = 0
    for e in report.free_extents:
        if e.end <= target.start or e.start >= target.end:
            outside_free += e.length
        else:
            outside_free += max(0, target.start - e.start) + max(0, e.end - target.end)

    moving = sum(f.total_blocks for f in blockers)
    if outside_free < moving:
        return infeasible(
            f"目标区外只剩 {_mib(outside_free, geometry)} 空闲，"
            f"而要腾出目标区需要把 {moving} 块（{_mib(moving, geometry)}）搬出去，"
            f"差 {moving - outside_free} 块。请调小要腾出的空间"
        )

    ordered = sorted(
        blockers,
        key=lambda f: (
            f.extents[0].start if side is FreeSpaceSide.HEAD else -f.extents[-1].end,
            f.file_id,
        ),
    )

    # avoid 必须包含**全部**不搬的占用，包括被保护策略拦下的那些：
    # 它们不在 report.files 里，但一样不能被写入。
    blocked = IntervalSet(report.protected_extents)
    blocked.add_many(e for f in report.files for e in f.extents)

    free = FreeSpaceMap(report.free_extents, capacity=total)
    ops: list[MoveOp] = []
    stuck: list[str] = []
    cursor = 0
    for i, f in enumerate(ordered):
        check_cancel(cancel, i)
        n = f.total_blocks
        dst = free.allocate(
            n, avoid=blocked, from_tail=from_tail, min_start=min_start, max_end=max_end
        )
        blocked.subtract(f.extents)
        if dst is None:
            stuck.append(f"{f.path}: 目标区外找不到 {n} 块的连续空闲")
            continue
        ops.append(
            MoveOp(
                op_id=cursor,
                file_id=f.file_id,
                path=f.path,
                src_extents=tuple(f.extents),
                dst_start=dst,
                verify=params.verify,
            )
        )
        cursor += 1
        # 归还源区：搬走以后那块空间确实空了，后续 op 可以复用（同一个
        # 是否需要串行的问题，以及同一条「目标区内的释放不参与落点」约束）。
        free.release(f.extents)

    if stuck:
        # 只要有一个挡路的文件搬不出去，目标区就不可能全空 —— 这时候
        # 交出一份"搬了一半"的计划是最坏的结果：用户会以为空间到手了。
        head = stuck[:3]
        more = f"（另有 {len(stuck) - 3} 个同类文件）" if len(stuck) > 3 else ""
        return infeasible(
            "",
            reasons=(
                f"目标区里有 {len(stuck)} 个文件搬不出去，无法完全腾空："
                + "；".join(head)
                + more,
                "建议调小要腾出的空间，或把目标改到卷的另一侧",
            ),
        )

    requires_serial = _needs_serial(ops)
    if requires_serial:
        notes.append("计划需要复用搬走腾出的空间，将以串行方式执行以保证读前写后安全")
    notes.append(
        f"需搬出 {len(ops)} 个文件、共 {moving} 块（{_mib(moving, geometry)}），"
        f"搬完后 {side.label}将有 {_mib(need, geometry)} 连续空闲"
    )

    problem = _audit_reclaim(ops, target)
    if problem:
        return infeasible(problem)

    return Plan(
        job_id=job_id,
        strategy=Strategy.RECLAIM,
        ops=tuple(ops),
        feasible=bool(ops),
        notes=tuple(notes),
        requires_serial=requires_serial,
        reclaim_extent=target,
    )


def _audit_reclaim(ops: Sequence[MoveOp], target: Extent) -> str:
    """自检：这串 op 真的能让 ``target`` 变全空吗。

    两条必须同时成立 —— 挡路文件都搬走了、落点没有一个落在目标区里。
    这是纯几何检查，跑一遍很便宜，但能挡住"参数改错一个符号就默默覆盖
    目标区"这类事故。返回空串表示通过。
    """
    for op in ops:
        dst = op.dst_extent
        if dst.start < target.end and dst.end > target.start:
            return f"内部自检失败：{op.path} 的落点落进了目标区"
    return ""


def _needs_serial(ops: Sequence[MoveOp]) -> bool:
    """任一 op 的目标区与"另一个 op 的源区"相交 ⇒ 必须串行。

    并发执行时，后一个 op 的写入可能落在前一个 op 尚未读完的源区上，
    结果是数据静默损坏。这种计划只能在"前一个完全结束后"才允许开始下一个。

    实现：把所有源区间排序后二分。朴素的双重循环在真实卷上是
    O(op²)，几千个文件要跑十几秒；而源区间互不重叠，只要看目标区左边界
    附近那一个就够。
    """
    if len(ops) < 2:
        return False
    srcs = sorted(
        (s.start, s.end, op.op_id) for op in ops for s in op.src_extents if s.length > 0
    )
    if not srcs:
        return False
    starts = [s[0] for s in srcs]
    for op in ops:
        dst = op.dst_extent
        i = bisect.bisect_left(starts, dst.end) - 1
        while i >= 0:
            start, end, owner = srcs[i]
            if end <= dst.start:
                # 源区间互不重叠且升序：比它更早的都不可能与 dst 相交
                if owner != op.op_id:
                    break
                i -= 1
                continue
            if owner != op.op_id:
                return True
            i -= 1
    return False


def validate_plan(plan: Plan, geometry_block_count: int) -> list[str]:
    """执行前的静态自检。返回问题列表，空列表表示通过。

    这是"宁可拒绝执行也不要写错的"最后一道闸门，故意做成纯函数以便单测。
    """
    problems: list[str] = []
    dsts: list[tuple[int, int, int]] = []  # (start, end, op_id)
    for op in plan.ops:
        dst = op.dst_extent
        if dst.end > geometry_block_count:
            problems.append(f"op{op.op_id}: 目标区越界 {dst} > {geometry_block_count}")
        if dst.start < 0:
            problems.append(f"op{op.op_id}: 目标区起点为负")
        if op.self_overlapping:
            problems.append(f"op{op.op_id}: 目标区与自身源区重叠（会自我覆盖）")
        if op.blocks <= 0:
            problems.append(f"op{op.op_id}: 块数为 0")
        dsts.append((dst.start, dst.end, op.op_id))

    # 目标区两两重叠：排序后只需比对相邻项（重叠必然发生在相邻者之间）
    dsts.sort()
    for prev, cur in zip(dsts, dsts[1:]):
        if cur[0] < prev[1]:
            problems.append(
                f"op{cur[2]}: 目标区与 op{prev[2]} 的目标区重叠 "
                f"[{cur[0]}, {cur[1]}) / [{prev[0]}, {prev[1]})"
            )

    if plan.requires_serial is False and _needs_serial(plan.ops):
        # 声明可并行，就必须真的没有"目标踩源"的情况。
        # 这里直接复用 _needs_serial 的排序二分：朴素双循环是 O(op²)，真实卷上
        # 两千多个 op 要跑一分钟，而它只是个自检。
        problems.append("计划声明可并行，但存在目标区与另一个 op 的源区重叠的情况")
    return problems
