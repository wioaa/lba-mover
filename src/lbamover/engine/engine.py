# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 wioaa. 完整条款见 LICENSE。

"""引擎门面。

分两层，职责不重叠：

* :class:`EngineCore` —— **同步**的状态机 + 编排。扫、规划、执行都是阻塞调用，
  没有线程，因此可以被 CLI、测试、UI 三种宿主复用，且行为完全一致。
* :class:`EngineService` —— 给 UI 用的线程宿主。持一个命令队列和一条工作线程，
  把阻塞调用搬离 GUI 线程。

为什么要这么切：旧版把「谁在跑、能不能取消」分散在八个 worker 里，每加一个
能力就复制一遍生命周期判定，最终演化出"取消没反应""按钮永久禁用"这一族
缺陷。现在只有一处状态机（:class:`EngineCore`），只有一处线程（Service），
按钮可用性由 ``StateEvent`` 单一驱动。
"""

from __future__ import annotations

import os
import queue
import threading
import time
import uuid
from dataclasses import replace
from typing import Callable

from ..contract.commands import (
    CancelJob,
    Command,
    PauseJob,
    Replan,
    ResumeJob,
    SetParams,
    Shutdown,
    StartJob,
    UpdateTarget,
)
from ..contract.enums import ExecMode, JobState, LogLevel, Strategy
from ..contract.events import (
    FragMapEvent,
    JobDoneEvent,
    LogEvent,
    PlanEvent,
    ProgressEvent,
    StateEvent,
)
from ..contract.models import FragReport, JobParams, JobSpec, Plan, Progress, VolumeInfo
from ..contract.ports import EventSink, NullSink
from .catalog import CatalogError, StaticCatalog
from .checkpoint import Checkpoint, CheckpointStore, JsonlJournal, default_state_dir
from .control import RunControl
from .errors import CancelledError, PlanRejected, PlanningCancelled
from .frag import DEFAULT_BUCKETS, analyze, bucketize, free_extents_from_files
from .planner import build_plan, validate_plan

#: 扫描进度的最小上报间隔（秒）。太密会淹掉 UI 事件队列，太疏进度条会一顿一顿。
#: 测试里可以把它改成 0，否则"毫秒内连抛三次"只会被节流成一次。
SCAN_PROGRESS_MIN_INTERVAL = 0.2
from .safety import DEFAULT_POLICY, ProtectionPolicy, audit_plan
from .scheduler import ExecutionResult, JobRunner

__all__ = ["EngineCore", "EngineService", "DeviceProviderError"]


class DeviceProviderError(RuntimeError):
    """打不开目标设备（权限不足、卷被占用、非 Windows）。"""


#: 状态机允许的迁移。写死在这里，非法迁移直接抛——避免 UI 把按钮逻辑写错
#: 之后引擎进入一个"看起来在跑其实没跑"的状态。
_ALLOWED: dict[JobState, set[JobState]] = {
    JobState.IDLE: {JobState.SCANNING, JobState.PLANNING, JobState.RUNNING, JobState.FAILED},
    # 扫描/规划期间允许进入 STOPPING：那两个阶段没有"在途 chunk"，停止是
    # 让循环在下一次检查点退出。不加这条的话，规划中按停止会打一行
    # "非法状态迁移" 警告然后继续把整轮算完 —— 用户看到的就是按钮没反应。
    JobState.SCANNING: {
        JobState.IDLE,
        JobState.PLANNING,
        JobState.STOPPING,
        JobState.FAILED,
        JobState.CANCELLED,
    },
    JobState.PLANNING: {
        JobState.IDLE,
        JobState.RUNNING,
        JobState.STOPPING,
        JobState.FAILED,
        JobState.CANCELLED,
    },
    JobState.RUNNING: {
        JobState.PAUSED,
        JobState.STOPPING,
        JobState.DONE,
        JobState.PARTIAL,
        JobState.FAILED,
        JobState.IDLE,
        JobState.PLANNING,
    },
    JobState.PAUSED: {JobState.RUNNING, JobState.STOPPING, JobState.CANCELLED, JobState.IDLE},
    JobState.STOPPING: {
        JobState.CANCELLED,
        JobState.DONE,
        JobState.PARTIAL,
        JobState.FAILED,
        JobState.IDLE,
    },
    JobState.DONE: {JobState.IDLE, JobState.SCANNING, JobState.PLANNING},
    JobState.PARTIAL: {JobState.IDLE, JobState.SCANNING, JobState.PLANNING},
    JobState.FAILED: {JobState.IDLE, JobState.SCANNING, JobState.PLANNING},
    JobState.CANCELLED: {JobState.IDLE, JobState.SCANNING, JobState.PLANNING},
}


class EngineCore:
    """同步引擎。所有公开方法都可从单一宿主线程调用。"""

    def __init__(
        self,
        sink: EventSink | None = None,
        catalog=None,
        state_dir: str | os.PathLike[str] | None = None,
        catalog_factory=None,
        policy: ProtectionPolicy | None = None,
    ) -> None:
        self.sink: EventSink = sink or NullSink()
        self.catalog = catalog or StaticCatalog()
        #: 每次扫描临时打开的目录服务（真机 NTFS 的 MFT 解析）。
        #: 与 ``catalog`` 二选一：``catalog_factory`` 优先。
        self.catalog_factory = catalog_factory
        self.policy: ProtectionPolicy = policy or DEFAULT_POLICY
        self._state_dir = state_dir
        self._seq = 0
        self._seq_lock = threading.Lock()

        self.state = JobState.IDLE
        self.volume: VolumeInfo | None = None
        self.params = JobParams()
        self.report: FragReport | None = None
        #: 上一次扫描是否走受限路径（未提权）。受限时只允许预览。
        self.restricted: bool = False
        self.plan: Plan | None = None
        self.job_id = ""
        self.control = RunControl()
        self.last_result: ExecutionResult | None = None
        self._last_progress_at = 0.0
        self._progress_interval = 0.08

    # -- 事件 -------------------------------------------------------------

    def _next_seq(self) -> int:
        with self._seq_lock:
            self._seq += 1
            return self._seq

    def _emit(self, event) -> None:
        self.sink.emit(event)

    def _log(self, level: LogLevel, message: str, detail: str = "") -> None:
        self._emit(LogEvent(level, message, detail, seq=self._next_seq(), job_id=self.job_id))

    def _set_state(self, new: JobState, reason: str = "") -> None:
        if new is self.state:
            return
        allowed = _ALLOWED.get(self.state)
        if allowed is not None and new not in allowed:
            # 不抛异常：状态机作者出错不应该让用户的任务崩掉，但要留痕
            self._log(
                LogLevel.WARNING,
                f"非法状态迁移 {self.state.value} -> {new.value}，已强制切换",
                detail=reason,
            )
        self.state = new
        self._emit(StateEvent(new, reason=reason, seq=self._next_seq(), job_id=self.job_id))

    # -- 目标 -------------------------------------------------------------

    def set_target(self, volume: VolumeInfo, params: JobParams | None = None) -> None:
        self.volume = volume
        self.params = params or self.params
        self.report = None
        self.plan = None
        self._emit(
            StateEvent(JobState.IDLE, reason=f"目标已切换：{volume.mount_point}", seq=self._next_seq())
        )

    # -- 扫描 -------------------------------------------------------------

    def scan(
        self,
        volume: VolumeInfo | None = None,
        *,
        bucket_count: int = DEFAULT_BUCKETS,
    ) -> FragReport:
        """扫描目标卷的文件分布，产出 :class:`FragReport`。"""
        vol = volume or self.volume
        if vol is None:
            raise ValueError("尚未选择目标卷")

        self._set_state(JobState.SCANNING, f"扫描 {vol.mount_point}")
        t0 = time.monotonic()
        # 扫描进度的时间基准与节流点：进入扫描就重置，否则上一轮的节流
        # 时间戳会让新扫描的头 0.2s 没有第一帧进度。
        self._scan_started_at = t0
        self._scan_emit_at = 0.0
        self._scan_log_at = 0.0
        self._emit(
            ProgressEvent(
                Progress(current_path=f"正在扫描 {vol.mount_point}", scanned_items=0),
                seq=self._next_seq(),
                job_id=self.job_id,
            )
        )
        cat = self.catalog
        owned = None
        restricted = False
        try:
            if self.catalog_factory is not None:
                cat = self._open_catalog(vol)
                owned = cat
                # 先告知代价再开跑：MFT 是秒级，逐文件查簇映射在百万文件级
                # 的卷上要几分钟。不说清楚，用户会以为程序卡死。
                if getattr(cat, "restricted", False):
                    self._log(
                        LogLevel.INFO,
                        f"未提权：改用目录遍历读取 {vol.mount_point}，"
                        "大卷可能需要几分钟。提权后走 $MFT 解析，通常几秒完成。",
                    )
            files = tuple(cat.list_files(vol))
            free = tuple(cat.free_extents(vol))
            restricted = bool(getattr(cat, "restricted", False))
            stats = getattr(cat, "stats", None)
            if stats is not None:
                self._log(
                    LogLevel.INFO,
                    f"文件表解析：{stats.summary(vol.geometry.block_size)}",
                    detail=f"耗时 {stats.elapsed_s * 1000:.0f} ms",
                )
                for note in stats.notes[:6]:
                    self._log(LogLevel.DEBUG, note)
        except CatalogError as exc:
            self._log(LogLevel.ERROR, str(exc))
            self._set_state(JobState.IDLE, "扫描失败")
            raise
        finally:
            if owned is not None:
                closer = getattr(owned, "close", None)
                if callable(closer):
                    try:
                        closer()
                    except OSError:
                        pass
        # 目录服务未必每读几项就回调一次（MFT 路径按 4096 条报一次），所以
        # 这里再查一遍：停止请求可能正好落在两次回调之间。
        if self.control.cancelled:
            self._set_state(JobState.CANCELLED, "用户停止")
            raise CancelledError("扫描已取消")
        if not free:
            # 目录服务没给自由空间时用补集推算，两条路径互相校验
            free = free_extents_from_files(vol.geometry, files)
            self._log(LogLevel.DEBUG, "目录未提供自由区间，已由已用区间反推")

        report = analyze(
            files,
            free,
            vol.geometry,
            bucket_count=bucket_count,
            elapsed_s=time.monotonic() - t0,
        )
        if restricted:
            # 受限报告要能被下游认出来，否则"看着能跑" → 真去执行 → 出事。
            report = replace(report, restricted=True)
            self._log(
                LogLevel.WARNING,
                "未提权，走的是目录遍历：自由空间由已用区间反推，"
                "打不开的文件不在统计内。可以先看分布，执行需要提权。",
            )
        self.restricted = restricted
        self.volume = vol
        self.report = report
        self._emit(FragMapEvent(report, seq=self._next_seq()))
        self._log(
            LogLevel.INFO,
            f"扫描完成：{report.file_count} 个文件 / {len(report.fragmented_files)} 个碎片文件，"
            f"文件碎片度 {report.file_frag_score:.1%}，自由空间碎片度 {report.free_frag_score:.1%}",
            detail=f"耗时 {report.elapsed_s * 1000:.0f} ms",
        )
        self._set_state(JobState.IDLE, "扫描完成")
        return report

    # -- 目录服务 ---------------------------------------------------------

    def _open_catalog(self, vol: VolumeInfo):
        """打开本次扫描用的目录服务，并把进度接出来。

        未提权的目录遍历在百万级文件的卷上要跑几十秒。没有进度的话，界面
        看起来像卡死——用户会去点第二次、第三次扫描。所以每 N 个文件往日志
        里丢一行，让他知道还在动。
        """
        factory = self.catalog_factory
        assert factory is not None
        try:
            return factory(vol, on_progress=self._scan_progress)
        except TypeError:
            # 注入的工厂可能只有 (volume) 一个参数（测试里就是这么写的）
            return factory(vol)

    def _scan_progress(self, seen: int, current: str) -> None:
        """上报遍历进度：事件给进度条，日志给追溯。

        两套节流各有各的用处：

        * **事件 0.2s** —— 进度条要"在动"的感觉，太稀疏会看着像卡住；
        * **日志 5s** —— 日志是给人翻记录的，每 0.2s 一行会把有用信息冲掉。

        以前只有日志（2.5s 一行），于是"扫描没有进度条"，大卷上用户只能盯着
        一片静止的界面猜它死没死。
        """
        now = time.monotonic()
        # 扫描/规划阶段的停止必须是"看得见"的：这两个阶段由引擎线程整段占住，
        # 命令队列无人消费，所以只能在循环内部（也就是这个回调里）查标志。
        if self.control.cancelled:
            raise CancelledError("扫描已取消")
        elapsed = now - getattr(self, "_scan_started_at", 0.0)
        if now - getattr(self, "_scan_emit_at", 0.0) >= SCAN_PROGRESS_MIN_INTERVAL:
            self._scan_emit_at = now
            self._emit(
                ProgressEvent(
                    Progress(
                        current_path=current,
                        elapsed_s=elapsed if elapsed > 0 else 0.0,
                        scanned_items=seen,
                    ),
                    seq=self._next_seq(),
                    job_id=self.job_id,
                )
            )
        if now - getattr(self, "_scan_log_at", 0.0) < 5.0:
            return
        self._scan_log_at = now
        self._log(
            LogLevel.INFO,
            f"正在遍历：已看 {seen} 个条目",
            detail=current,
        )

    # -- 保护策略 ---------------------------------------------------------

    def _screened_report(self, cancel=None) -> FragReport:
        """按保护策略过滤后的报告。

        **原报告保持不动**：执行前审计要靠它认出"这个文件本来是受保护的"，
        如果这里把原报告也换掉，审计就再也说不清为什么该拦。
        """
        assert self.report is not None
        allowed, blocked = self.policy.screen(self.report.files, cancel=cancel)
        if not blocked:
            return self.report
        counts: dict[str, int] = {}
        for _f, reason in blocked:
            counts[reason] = counts.get(reason, 0) + 1
        detail = "；".join(f"{k}×{v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1]))
        self._log(LogLevel.INFO, f"保护策略拦下 {len(blocked)} 个文件，不参与本次整理", detail)
        buckets = bucketize(
            self.report.geometry,
            allowed,
            self.report.free_extents,
            len(self.report.buckets) or DEFAULT_BUCKETS,
        )
        # 被拦下的文件区间单独留一份：它们不会被搬，但"可用空间整理"必须
        # 知道目标区里哪些块是搬不动的，否则会承诺一个腾不出来的空间。
        protected = tuple(e for f, _why in blocked for e in f.extents)
        return replace(
            self.report, files=allowed, buckets=buckets, protected_extents=protected
        )

    # -- 执行器选择 -------------------------------------------------------

    def uses_cluster_mover(self, plan: Plan | None = None) -> bool:
        """是否走 NTFS 自己的搬迁原语（此时不需要、也不能要锁定的裸块设备）。"""
        plan = plan or self.plan
        vol = self.volume
        if vol is None or os.name != "nt":
            return False
        # 缓存模式（磁盘或内存）必须拿到可读写的**块设备**才能中转。而
        # MOVE_FILE 路径刻意不打开裸设备（它要开文件句柄），所以这里必须
        # 让开 —— 否则 ``runner.src`` 是 None，缓存引擎第一个 read 就炸。
        if self.params.exec_mode is not ExecMode.NATIVE:
            return False
        if not vol.filesystem.upper().startswith("NTFS"):
            return False
        if plan is not None and not plan.strategy.writes_blocks:
            return False
        return True

    def check_exec_mode(self, plan: Plan | None) -> None:
        """缓存引擎的硬闸门：已挂载的 NTFS 卷一律拒绝。

        裸写绕过文件系统，会直接覆盖 ``$MFT`` 指着的簇区 —— 文件系统当场
        损坏，而且损坏是"看起来成功了"的那种：数据写进去了，元数据没跟。
        真机整理只有 ``MOVE_FILE`` 一条路。

        这道闸门放在**执行前**而不是构造参数里，是因为 ``JobParams`` 可以在
        界面上随时改，而卷是运行时才知道的。

        内存缓存与磁盘缓存在这一点上**完全一样**：中转介质是内存不代表写入
        目标的方式变了 —— 它仍然是裸写块设备。
        """
        if not self.params.exec_mode.uses_cache:
            return
        vol = self.volume
        if vol is None:
            return
        if vol.filesystem.upper() == "NTFS" and vol.is_mounted:
            raise PlanRejected(
                [
                    f"当前选的是「{self.params.exec_mode.value}」搬运，"
                    f"它要裸写 {vol.mount_point} 的块设备；"
                    "已挂载的 NTFS 卷这样做会绕过文件系统、覆盖 $MFT 指着的簇区，"
                    "导致卷损坏，所以被拒绝。",
                    "要整理这块盘：把「搬运方式」换回默认的盘内搬簇"
                    "（FSCTL_MOVE_FILE），它由文件系统自己搬，不需要锁卷。",
                    "缓存与内存缓存只适用于卷镜像和内存盘。",
                ]
            )
        if self.params.exec_mode is ExecMode.CACHED and not self.params.cache_dir.strip():
            raise PlanRejected(["缓存搬运必须指定工作目录（施工盘应指向另一块盘）"])

    def make_executor_factory(self, plan: Plan | None = None):
        """返回 ``factory(runner) -> Executor``；``None`` 表示用逐块拷贝。"""
        if self.params.exec_mode is ExecMode.CACHED:
            return self._make_cached_factory()
        if self.params.exec_mode is ExecMode.MEMCACHED:
            return self._make_memcached_factory()
        if not self.uses_cluster_mover(plan):
            return None
        from ..devices.win32 import Win32ClusterMover

        from .executor import NtfsMoveExecutor

        volume = self.volume
        cluster_size = volume.geometry.block_size  # NTFS 卷的块大小 == 簇大小

        def factory(runner) -> "NtfsMoveExecutor":
            mover = Win32ClusterMover(volume.device_path)
            guard = None
            if self.params.preoccupy_target:
                from .preoccupy import PreoccupyGuard

                # 占位文件必须落在**目标卷自己**上：MOVE_FILE 只在同卷内搬簇。
                guard = PreoccupyGuard(mover, volume.mount_point, cluster_size)
            return NtfsMoveExecutor(
                mover,
                runner.params,
                self.control,
                cluster_size=cluster_size,
                limiter=runner.limiter,
                on_chunk=runner.chunk_callback,
                on_retry=runner.retry_callback,
                verify=runner.params.verify,
                preoccupy=guard,
            )

        return factory

    def _make_cached_factory(self):
        """缓存引擎的工厂。**与上面的 MOVE_FILE 工厂没有任何共享代码。**"""
        from .cache_engine import CacheConfig, CachedCopyExecutor

        work_dir = self.params.cache_dir
        chunk = self.params.chunk_blocks

        def factory(runner):
            return CachedCopyExecutor(
                runner.src,
                runner.dst,
                runner.params,
                CacheConfig(work_dir=work_dir, chunk_blocks=chunk),
                control=self.control,
            )

        return factory

    def _make_memcached_factory(self):
        """内存块池引擎的工厂。与上面两个工厂**没有任何共享代码**。"""
        from .memcache_engine import MemCacheConfig, MemCacheExecutor

        config = MemCacheConfig.from_params(self.params)

        def factory(runner):
            return MemCacheExecutor(
                runner.src,
                runner.dst,
                runner.params,
                config,
                control=self.control,
            )

        return factory

    # -- 规划 -------------------------------------------------------------

    def _cancel_requested(self) -> bool:
        """给规划器的取消查询。**只读**：不要在这里重置任何标志。"""
        return self.control.cancelled

    def make_plan(
        self,
        strategy: Strategy,
        file_ids: tuple[str, ...] = (),
        *,
        params: JobParams | None = None,
    ) -> Plan:
        if self.report is None or self.volume is None:
            raise ValueError("请先扫描目标卷")
        p = params or self.params
        # 取消标志是**一次性**的：上一轮规划被停掉之后，下一次规划必须能正常
        # 跑（否则"改一下强度想重新预演"会立刻又被取消，看起来像卡死）。
        #
        # 判定依据是 STOPPING —— 它是"有人正在等这次停止生效"的唯一状态。
        # 别的状态里出现取消标志，只能说明那是上一轮留下的。
        if self.state is not JobState.STOPPING:
            self.control = RunControl()
        self.job_id = f"job-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        self._set_state(JobState.PLANNING, f"规划 {strategy.value}")

        try:
            plan_report = self._screened_report(cancel=self._cancel_requested)
            plan = build_plan(
                self.job_id,
                strategy,
                plan_report,
                file_ids=file_ids,
                params=p,
                cancel=self._cancel_requested,
            )
            problems = validate_plan(plan, self.volume.geometry.block_count)
        except PlanningCancelled:
            # 取消不是"计划不可行"，也不能留下一份"看似正常"的空计划：
            # 界面会把空计划显示成"没有需要整理的文件"，用户以为盘很健康。
            self._log(
                LogLevel.INFO,
                "已停止规划：本次没有生成计划，也没有写入任何数据",
            )
            self._set_state(JobState.CANCELLED, "用户停止")
            raise CancelledError("规划已取消") from None
        if problems:
            plan = replace(plan, feasible=False, reasons=tuple(problems))
        self.plan = plan
        self.params = p
        self._emit(PlanEvent(plan, seq=self._next_seq(), job_id=self.job_id))
        for reason in plan.reasons:
            self._log(LogLevel.WARNING, reason)
        for note in plan.notes:
            self._log(LogLevel.INFO, note)
        self._set_state(JobState.IDLE, "规划完成")
        return plan

    # -- 执行 -------------------------------------------------------------

    def execute(
        self,
        plan: Plan | None = None,
        device=None,
        *,
        resume: bool = True,
        halt_on_error: bool = False,
        open_device_fn: Callable[[VolumeInfo], object] | None = None,
    ) -> ExecutionResult:
        """执行计划。``device`` 与 ``open_device_fn`` 二选一。

        返回 :class:`ExecutionResult`；取消不是失败，用 ``result.cancelled`` 区分。
        """
        plan = plan or self.plan
        if plan is None:
            raise ValueError("没有可执行的计划")
        if self.volume is None:
            raise ValueError("尚未选择目标卷")
        # 受限扫描（未提权）只能看，不能改：自由空间是反推的、打不开的文件
        # 不在统计里，按这种报告去挪数据等于拿别人的簇当空地用。
        if self.report is not None and self.report.restricted:
            message = (
                "本次扫描是受限模式（未提权），只能预览。"
                "执行需要读取卷并搬簇，请点标题栏的权限徽标提权重启后重新扫描。"
            )
            self._log(LogLevel.ERROR, message)
            raise PlanRejected([message])
        # 顺序要紧：先判"计划本身是否允许执行"，再判"有没有活可干"。
        # 反过来写的话，一份明确标记为不可行的空计划会被当成"没事可做"
        # 静默通过 —— 用户以为跑完了，实际上什么都没做。
        problems = validate_plan(plan, self.volume.geometry.block_count)
        if problems:
            for p in problems:
                self._log(LogLevel.ERROR, p)
            raise PlanRejected(problems)
        if not plan.feasible:
            for reason in plan.reasons:
                self._log(LogLevel.ERROR, reason)
            raise PlanRejected(list(plan.reasons) or ["计划标记为不可行"])

        self.check_exec_mode(plan)
        # 预占与半锁定都挂在 MOVE_FILE 路径上（占位文件、簇级共享锁），缓存
        # 引擎写裸块设备，用不上。用户勾了却什么都不发生，比报错更难查 ——
        # 至少说一句，别让诊断报告里那句"预占=开"变成假话。
        if self.params.exec_mode.uses_cache and (
            self.params.preoccupy_target or self.params.partial_lock
        ):
            self._log(
                LogLevel.WARNING,
                "预占目标区与半锁定簇区间只作用于盘内搬簇（MOVE_FILE），"
                f"当前是「{self.params.exec_mode.value}」搬运，这两项被忽略",
            )

        # 执行前复核：计划里不能有受保护对象，搬完必须留够空闲。
        # 规划阶段已经过滤过一次，这里再查一次——少这一道就是漏洞，因为
        # "规划时过滤了"依赖每一个调用方都记得，而调用方会越来越多。
        audit = audit_plan(plan, self.report, self.policy, volume=self.volume)
        if not audit.allowed:
            for reason in audit.reasons:
                self._log(LogLevel.ERROR, f"审计未通过：{reason}")
            for path, why in audit.blockers:
                self._log(LogLevel.ERROR, f"{path} —— {why}")
            raise PlanRejected(list(audit.reasons))
        self._log(
            LogLevel.INFO,
            f"执行前审计通过：搬完后剩余 {audit.free_after_blocks} 块空闲"
            f"（安全下限 {audit.required_free_blocks} 块）",
        )

        if not plan.ops:
            self._log(LogLevel.WARNING, "计划里没有可执行的操作")
            result = ExecutionResult()
            self.last_result = result
            self._emit(JobDoneEvent(JobState.DONE, message="没有需要搬运的数据", seq=self._next_seq(), job_id=plan.job_id))
            return result

        self.job_id = plan.job_id
        self.control = RunControl()
        factory = self.make_executor_factory(plan)
        dev = device
        if factory is None and dev is None:
            dev = (open_device_fn or _default_open)(self.volume)

        state_dir = self._state_dir if self._state_dir is not None else default_state_dir()
        store = CheckpointStore(os.path.join(state_dir, f"{plan.job_id}.checkpoint.json"))
        journal = JsonlJournal(os.path.join(state_dir, f"{plan.job_id}.jsonl"))

        checkpoint: Checkpoint | None = None
        if resume and store.exists:
            checkpoint = store.load()
            if checkpoint is not None and checkpoint.plan_hash != plan.plan_hash:
                self._log(
                    LogLevel.WARNING,
                    "断点与当前计划不匹配（计划已变化），将从头执行",
                )
                checkpoint = None
            elif checkpoint is not None:
                self._log(
                    LogLevel.INFO,
                    f"发现断点：已完成 {len(checkpoint.completed_ops)}/{plan.op_count} 个文件，将续做",
                )
        elif not resume:
            store.clear()

        self._set_state(JobState.RUNNING, "开始执行")
        runner = JobRunner(
            dev,
            dev,
            self.params,
            self.control,
            store=store,
            journal=journal,
            on_progress=self._on_progress,
            on_log=lambda m: self._log(LogLevel.INFO, m),
            halt_on_error=halt_on_error,
            executor_factory=factory,
        )

        try:
            result = runner.run(plan, resume=checkpoint)
        except CancelledError:
            self._set_state(JobState.CANCELLED, "已停止")
            result = ExecutionResult(cancelled=True)
        except BaseException as exc:  # noqa: BLE001 - 任何异常都要把状态机推进到终态
            self._log(LogLevel.ERROR, f"执行失败：{type(exc).__name__}: {exc}")
            self._set_state(JobState.FAILED, str(exc))
            journal.append({"event": "abort", "error": f"{type(exc).__name__}: {exc}"})
            journal.close()
            raise
        finally:
            journal.close()

        self.last_result = result
        # 结局判定必须三档。原来只有"失败/其它"，于是"19 个成功 1 个失败"
        # 直接落进 DONE，界面显示「已完成」—— 用户以为整盘整理好了，实际
        # 还有文件原样躺在碎片里。这不是措辞问题，是状态在撒谎。
        if result.cancelled:
            self._set_state(JobState.CANCELLED, "用户停止")
        elif result.failed_ops and not result.moved_ops:
            self._set_state(JobState.FAILED, f"全部 {result.failed_ops} 个文件失败")
        elif result.failed_ops:
            self._set_state(
                JobState.PARTIAL,
                f"{result.moved_ops} 个完成、{result.failed_ops} 个失败",
            )
        else:
            self._set_state(JobState.DONE, "执行完成")

        # 失败原因归并成"同类错误 × 个数"：几十条逐行刷屏没人看得进去，
        # 而归并之后一眼就能看出是"都被独占打开"还是"卷写保护"。
        if result.failed_ops:
            for summary, count in _summarize_errors(result.errors):
                self._log(
                    LogLevel.WARNING,
                    f"{count} 个文件失败：{summary}",
                )

        message = "已停止" if result.cancelled else (
            f"完成 {result.moved_ops} 个文件"
            + (f"，{result.failed_ops} 个失败" if result.failed_ops else "")
            + (f"（{result.aborted}）" if result.aborted else "")
        )
        self._emit(
            JobDoneEvent(
                self.state,
                moved_ops=result.moved_ops,
                failed_ops=result.failed_ops,
                skipped_ops=result.skipped_ops,
                bytes_moved=result.bytes_moved,
                elapsed_s=result.elapsed_s,
                message=message,
                seq=self._next_seq(),
                job_id=plan.job_id,
            )
        )
        if not result.cancelled and result.failed_ops == 0:
            store.clear()  # 全部成功才清断点；有失败则留着便于续做
        return result

    def _on_progress(self, snapshot: Progress) -> None:
        now = time.monotonic()
        if now - self._last_progress_at < self._progress_interval and snapshot.ratio < 1.0:
            return
        self._last_progress_at = now
        self._emit(ProgressEvent(snapshot, seq=self._next_seq(), job_id=self.job_id))


def _summarize_errors(errors: list[str], limit: int = 3) -> list[tuple[str, int]]:
    """把逐条 ``路径: 原因`` 归并成 ``[(原因, 个数), ...]``，按个数降序。

    失败几十个文件时逐行刷屏等于没有信息：用户真正要知道的是"是同一个原因
    还是各不相同的、要不要重试"。归并之后一眼可判。
    """
    counts: dict[str, int] = {}
    for item in errors:
        _path, sep, reason = item.partition(": ")
        key = reason if sep else item
        counts[key] = counts.get(key, 0) + 1
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    if len(ordered) <= limit:
        return ordered
    rest = sum(count for _key, count in ordered[limit:])
    return ordered[:limit] + [(f"其它 {len(ordered) - limit} 类错误", rest)]


def _default_open(volume: VolumeInfo):
    """默认设备打开策略：真机走 win32，其余直接报错。"""
    from ..devices import DeviceSpec, open_device

    if not os.name == "nt":
        raise DeviceProviderError("原始卷设备仅在 Windows 上可用")
    return open_device(
        DeviceSpec(
            kind="win32",
            path=volume.device_path,
            block_size=volume.geometry.block_size,
            writable=True,
            lock_volume=not volume.is_mounted,
        )
    )


# --------------------------------------------------------------------------
# 线程宿主
# --------------------------------------------------------------------------


class EngineService:
    """把 :class:`EngineCore` 搬到工作线程，供 GUI 使用。

    命令分发规则（重要）：**暂停 / 继续 / 停止 / 改参数不走命令队列**，
    它们在 :meth:`submit` 里直接作用于线程安全的 :class:`RunControl`。
    原因：队列由正在执行任务的这条线程消费，任务跑起来之后队列就没人读了，
    暂停命令会永远排在后面。旧版的"取消没反应"正是这个结构造成的。
    """

    def __init__(self, core: EngineCore, device_provider: Callable | None = None) -> None:
        self.core = core
        self.device_provider = device_provider
        self._queue: queue.Queue[Command] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._running = threading.Event()
        self._device = None
        self._device_owned = False
        self._busy = threading.Event()

    # -- 生命周期 ---------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._running.set()
        self._thread = threading.Thread(target=self._loop, name="lba-engine", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self.core.control.request_cancel()
        self._running.clear()
        self._queue.put(Shutdown())
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None
        self._close_device()

    @property
    def busy(self) -> bool:
        return self._busy.is_set()

    # -- 提交 -------------------------------------------------------------

    def submit(self, cmd: Command) -> None:
        if isinstance(cmd, PauseJob):
            self.core.control.request_pause()
            self.core._set_state(JobState.PAUSED, "用户暂停")
            return
        if isinstance(cmd, ResumeJob):
            self.core.control.request_resume()
            self.core._set_state(JobState.RUNNING, "用户继续")
            return
        if isinstance(cmd, CancelJob):
            self.core.control.request_cancel()
            # 只有"正在占用引擎线程"的状态才需要 STOPPING 这个中间态。
            # 空闲时按停止（按钮本来就禁用）不该把状态机推进一个不存在的阶段。
            if self.core.state.is_active:
                self.core._set_state(JobState.STOPPING, "用户停止")
            if not cmd.keep_checkpoint:
                self._queue.put(Shutdown())  # 复用队列做"尽快收工"信号
            return
        if isinstance(cmd, SetParams):
            # 只有限速与校验开关支持热更新；其余参数改动需要重新规划
            self.core.params = replace(
                self.core.params,
                rate_limit_mbps=cmd.params.rate_limit_mbps,
                verify=cmd.params.verify,
            )
            return
        self._queue.put(cmd)

    # -- 工作线程 ---------------------------------------------------------

    def _loop(self) -> None:
        while self._running.is_set():
            try:
                cmd = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self._handle(cmd)
            except CancelledError as exc:
                # 取消不是命令失败。**绝不能**落到下面的分支：那会先打一行
                # "命令 X 执行失败" 再把状态改成 IDLE，用户按的停止就变成了
                # "什么都没发生，界面又回到可以开始的样子"。
                if self.core.state.is_active:
                    self.core._set_state(JobState.CANCELLED, str(exc) or "已取消")
            except Exception as exc:  # noqa: BLE001 - 工作线程不能死
                self.core._log(LogLevel.ERROR, f"命令 {cmd.name} 执行失败：{exc}")
                self.core._set_state(JobState.IDLE, "命令失败")
            finally:
                self._busy.clear()

        self._close_device()

    def _handle(self, cmd: Command) -> None:
        if isinstance(cmd, Shutdown):
            self._running.clear()
            return
        self._busy.set()
        if isinstance(cmd, UpdateTarget):
            if cmd.params is not None:
                self.core.params = cmd.params
            self._close_device()
            self.core.set_target(cmd.volume, cmd.params)
            self.core.scan(cmd.volume)
            if cmd.strategy is not None and cmd.strategy.writes_blocks:
                # 预览：让用户在点「开始」之前就看到会动多少数据
                self.core.make_plan(cmd.strategy, cmd.file_ids)
            return
        if isinstance(cmd, Replan):
            if self.core.report is None:
                self.core._log(LogLevel.WARNING, "还没有扫描结果，先扫描再预演")
                return
            self.core.make_plan(cmd.strategy, cmd.file_ids)
            return
        if isinstance(cmd, StartJob):
            spec = cmd.spec
            if spec is not None:
                self.core.params = spec.params
                self.core.scan(spec.volume)
                plan = self.core.make_plan(spec.strategy, spec.file_ids)
            else:
                if self.core.report is None:
                    raise ValueError("请先扫描目标卷")
                plan = self.core.plan or self.core.make_plan(Strategy.COALESCE)
            if not plan.ops:
                for reason in plan.reasons:
                    self.core._log(LogLevel.WARNING, reason)
                self.core._log(LogLevel.WARNING, "没有可执行的整理操作")
                return
            if self.core.uses_cluster_mover(plan):
                # 真机 NTFS：执行器自己开卷 + 开文件。
                # 这里刻意**不**打开裸块设备——Win32VolumeDevice 写入前要求
                # 锁卷，而锁了卷就打不开卷上的文件，MOVE_FILE 也就无从谈起。
                self.core.execute(plan, None)
            else:
                # 必须在**打开设备之前**判一次执行模式。设备构造期就会拒绝
                # "writable 但没锁卷"，而那条例外（"对原始卷写入必须先锁定卷"）
                # 说的是实现细节，用户读不出"你选错了搬运方式"这层意思 ——
                # 2.0.0K 实测：memeched 选在已挂载的 F: 上，日志只有这一句，
                # 没有任何修复方向。这里先过闸门，报的是能照做的话。
                self.core.check_exec_mode(plan)
                self._device = self._open(self.core.volume)
                self.core.execute(plan, self._device)
                self._release_device()
            return

    def _open(self, volume):
        """打开设备。``device_provider`` 提供的是**宿主所有**的设备（例如
        演示卷），引擎只有使用权，任务结束后不能替宿主关掉。"""
        if self.device_provider is not None:
            self._device_owned = False
            return self.device_provider(volume)
        self._device_owned = True
        return _default_open(volume)

    def _release_device(self) -> None:
        """任务结束释放设备：只关自己打开的。"""
        if not self._device_owned:
            self._device = None
            return
        self._close_device()

    def _close_device(self) -> None:
        dev, self._device = self._device, None
        if dev is not None:
            try:
                dev.close()
            except OSError:
                pass
