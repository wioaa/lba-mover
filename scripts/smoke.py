# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 wioaa. 完整条款见 LICENSE。

"""冒烟验证：一次跑完「引擎 → 数据一致性 → UI 装配 → UI 驱动执行」。

为什么要有独立冒烟脚本而不是只跑 pytest：

* pytest 无法证明 **GUI 能起来**。控件装配错一个信号，单测全绿而窗口白屏；
* pytest 里的 UI 测试通常只做静态构造，这里要求真正走完一次
  「扫描 → 规划 → 执行 → 校验」，并且通过引擎线程而不是直接调函数。

用法::

    PYTHONPATH=src python scripts/smoke.py           # 全量
    PYTHONPATH=src python scripts/smoke.py --no-gui  # 无 Qt 环境

退出码 0 = 全过。
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
import traceback

# 让脚本能直接跑，不要求 pip install -e
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# 冒烟必须**自给自足**：它验证的是"默认配置下能不能跑通"，不能被开发机上
# 真实存在的那份用户配置影响（比如上次手工把策略停在「腾出可用空间」，
# 冒烟就会因为恢复了这个策略而失败 —— 那不是产品坏了，是验证不干净）。
# 每个进程一个临时配置，跑完随临时目录一起消失。
_SMOKE_CONFIG_DIR = tempfile.mkdtemp(prefix="lbamover-smoke-")
os.environ["LBAMOVER_CONFIG"] = os.path.join(_SMOKE_CONFIG_DIR, "settings.json")

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn) -> bool:
    t0 = time.monotonic()
    try:
        detail = fn() or ""
        RESULTS.append((name, True, str(detail)))
        print(f"  [ OK ] {name}  ({time.monotonic() - t0:.2f}s)  {detail}")
        return True
    except Exception as exc:  # noqa: BLE001 - 冒烟脚本要把所有失败都收齐
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"  [FAIL] {name}  {type(exc).__name__}: {exc}")
        traceback.print_exc(limit=4)
        return False


# ----------------------------------------------------------------------
# 1. 引擎
# ----------------------------------------------------------------------


def engine_roundtrip():
    from lbamover.contract.enums import Strategy
    from lbamover.contract.models import JobParams
    from lbamover.devices.memory import MemoryDevice
    from lbamover.engine.synth import apply_plan, build_layout, populate, verify
    from lbamover.cli import _run_pipeline

    layout = build_layout(3072, file_count=22, seed=99)
    dev = MemoryDevice(layout.total_blocks, layout.geometry.block_size, name="smoke")
    populate(dev, layout)
    assert verify(dev, layout) == [], "合成卷填充后立即出现不一致"
    code = _run_pipeline(
        layout,
        dev,
        strategy=Strategy.COALESCE,
        params=JobParams(chunk_blocks=48, concurrency=2, queue_depth=3),
        quiet=True,
    )
    assert code == 0, "_run_pipeline 返回非 0"
    return "20+ 文件搬迁并逐块校验一致"


def memory_bound():
    """验证流水线内存上界确实由参数决定，且队列深度真的限制了在途数据。"""
    from lbamover.contract.models import JobParams
    from lbamover.devices.memory import MemoryDevice
    from lbamover.engine.chunk import slice_move_op
    from lbamover.engine.control import RunControl
    from lbamover.engine.pipeline import ChunkPipeline
    from lbamover.contract.models import Extent, MoveOp

    params = JobParams(block_size=4096, chunk_blocks=16, queue_depth=2, concurrency=1)
    src = MemoryDevice(512, 4096, name="src")
    dst = MemoryDevice(512, 4096, name="dst")
    src.fill_pattern(5)
    op = MoveOp(0, "f", "f.bin", (Extent(0, 128),), dst_start=256)
    slices = slice_move_op(op, params.chunk_blocks)
    pipe = ChunkPipeline(src, dst, params, RunControl())
    res = pipe.run_op(op)
    assert res.ok, res.error
    assert res.blocks_done == 128, res.blocks_done
    assert dst.read_blocks(256, 128) == src.read_blocks(0, 128), "数据不一致"
    budget = params.buffer_budget_bytes
    assert budget == 16 * 4096 * 2 * 1, budget
    return f"{len(slices)} 个 chunk，内存上界 {budget} B"


def retry_and_cancel():
    from lbamover.contract.models import Extent, JobParams, MoveOp
    from lbamover.devices.memory import MemoryDevice
    from lbamover.engine.control import RunControl
    from lbamover.engine.pipeline import ChunkPipeline

    params = JobParams(block_size=4096, chunk_blocks=8, queue_depth=2, max_retries=3,
                       retry_base_ms=1)
    src = MemoryDevice(256, 4096, name="src")
    dst = MemoryDevice(256, 4096, name="dst")
    src.fill_pattern(3)
    src.fail_next_reads = 2  # 前两次读失败，应被重试吃掉
    op = MoveOp(0, "f", "f.bin", (Extent(0, 64),), dst_start=128)
    pipe = ChunkPipeline(src, dst, params, RunControl())
    res = pipe.run_op(op)
    assert res.ok, f"重试未生效: {res.error}"
    assert res.retries >= 2, res.retries
    assert dst.read_blocks(128, 64) == src.read_blocks(0, 64)

    # 取消：预置取消信号，应立即返回 cancelled 而不是挂住
    ctrl = RunControl()
    ctrl.request_cancel()
    pipe2 = ChunkPipeline(src, dst, params, ctrl)
    res2 = pipe2.run_op(MoveOp(1, "g", "g.bin", (Extent(70, 40),), dst_start=200))
    assert res2.cancelled or not res2.ok, "取消未被识别"
    return f"重试 {res.retries} 次后成功；取消立即返回"


def ntfs_mft_scan():
    """真机路径的核心：从 NTFS 元数据里读出「文件 → 簇区间」。

    跑在结构合法的合成镜像上——没有管理员权限的机器也必须能验证它，
    否则"支持 NTFS"就只是句口号。
    """
    from lbamover.devices.memory import MemoryDevice
    from lbamover.ntfs.catalog import MftCatalog
    from lbamover.ntfs.synth import build_ntfs_image

    dev = MemoryDevice(1024, 4096, writable=True, name="ntfs.img")
    info = build_ntfs_image(dev, total_clusters=1024, record_slots=64)
    cat = MftCatalog.open(dev)
    stats = cat.scan()
    assert stats.records_bad == 0, f"坏记录 {stats.records_bad} 条"

    got = {f.path: f.extents for f in cat.list_files(None)}
    for name, extents in info.layout:
        assert got.get(name) == extents, f"{name} 解析结果 {got.get(name)} != {extents}"
    assert stats.free_source == "bitmap", stats.free_source
    return f"{len(got)} 个文件，簇区间逐段一致"


def protection_screens():
    """保护层：系统目录/页面文件/元文件必须被挡在计划之外。"""
    from lbamover.contract.models import Extent, FileFrag
    from lbamover.engine.safety import DEFAULT_POLICY

    def v(path, fid="99", attrs=0):
        return DEFAULT_POLICY.verdict(FileFrag(fid, path, (Extent(0, 4),), attributes=attrs))

    assert v("$MFT", fid="3") is not None
    assert v("D:" + chr(92) + "Windows" + chr(92) + "System32" + chr(92) + "a.dll") is not None
    assert v("D:" + chr(92) + "pagefile.sys") is not None
    assert v("D:" + chr(92) + "data" + chr(92) + "a.bin") is None
    return "元文件/系统目录/页面文件被拦，普通文件放行"


def restricted_scan():
    """未提权扫描：走目录遍历，能出真实分布，但标记为受限。

    这条路径是"没管理员权限时点扫描不至于直接失败"的唯一保障，所以冒烟
    必须覆盖它；用注入的假遍历器跑，不依赖 Windows 也不需要真盘。
    """
    from lbamover.contract.models import Extent, Geometry, VolumeInfo
    from lbamover.contract.enums import VolumeKind
    from lbamover.engine.engine import EngineCore
    from lbamover.engine.errors import PlanRejected
    from lbamover.platform.dirscan import DirectoryCatalog

    geo = Geometry(4096, 1000)
    vol = VolumeInfo(
        r"\\.\Q:", "Q:" + chr(92), "t", "NTFS", VolumeKind.FIXED, geo,
        free_bytes=500 * 4096, writable=True,
    )
    entries = [("Q:" + chr(92) + "a.bin", 0, 8192), ("Q:" + chr(92) + "b.bin", 0, 4096)]
    runs = {"Q:" + chr(92) + "a.bin": ((0, 100, 2), (2, -1, 3), (5, 40, 1)),
            "Q:" + chr(92) + "b.bin": ((0, 200, 1),)}

    def factory(_vol, on_progress=None):
        return DirectoryCatalog(
            _vol, scanner=lambda _m: iter(entries), query=lambda p: runs.get(p, ())
        )

    core = EngineCore(catalog_factory=factory)
    core.set_target(vol)
    report = core.scan()
    assert report.restricted is True, "未提权扫描必须标记为受限"
    assert report.file_count == 2
    # 稀疏洞被跳过、LCN 乱序被排序
    assert report.files[0].extents == (Extent(40, 1), Extent(100, 2))

    # 受限报告不许执行
    from lbamover.contract.enums import Strategy
    from lbamover.contract.models import MoveOp, Plan

    plan = Plan("j", Strategy.COALESCE, ops=(MoveOp(0, "walk-1", "x", (Extent(0, 1),), 900),))
    try:
        core.execute(plan, device=object())
    except PlanRejected as exc:
        assert "未提权" in str(exc) or "受限" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("受限报告竟然允许执行")
    return "目录遍历出分布 + 受限标记 + 拒绝执行"


# ----------------------------------------------------------------------
# 2. UI
# ----------------------------------------------------------------------


def pump(app, predicate, timeout=25.0, label=""):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    raise TimeoutError(f"等待超时：{label}")


def ui_roundtrip(app):
    from lbamover.ui.app import build_app

    window_holder = {}

    def build():
        a, w = build_app(["--demo"])
        window_holder["w"] = w
        w.show()
        a.processEvents()
        return w

    w = build()
    app2 = None
    from PySide6.QtWidgets import QApplication

    app2 = QApplication.instance()

    pump(app2, lambda: w.picker.count() > 0, label="卷列表装载")
    assert w.picker.count() >= 1, "卷列表为空"
    assert w._volume is not None, "未自动选中目标卷"
    assert w.picker.current() is not None
    # 演示模式下必须选中演示卷，否则会拿合成布局去扫真盘
    from lbamover.ui.main_window import DEMO_DEVICE_PATH

    pump(app2, lambda: w._volume is not None and w._volume.device_path == DEMO_DEVICE_PATH,
         label="演示卷选中")
    assert w._volume.device_path == DEMO_DEVICE_PATH, f"选中的是 {w._volume.device_path}"

    # 走真实按钮路径：扫描 / 预演
    w._on_scan()
    pump(app2, lambda: w._report is not None, label="扫描完成")
    assert w._report.file_count > 0, "扫描结果为空"
    assert w.frag_map._report is not None, "分布图未收到报告"
    pump(app2, lambda: w._plan is not None, label="规划完成")
    assert w._plan.op_count > 0, "预演没有产生操作"

    # 执行：**走真实的「开始整理」按钮路径**，只把确认对话框换成"用户点了是"。
    #
    # 这里曾经是"直接 submit(StartJob)"并注释说明"确认框在无头环境没法交互，
    # 所以绕过闸门"—— 结果 2.0.0A 里 `_confirm_write` 用身份比较判返回值
    # （PySide6 的 question() 返回 int），永远返回 False，用户点「开始整理」
    # 什么都不会发生，而冒烟全绿。**闸门本身必须被跑到**，不能绕过。
    import lbamover.ui.main_window as mw_mod

    class _YesBox:
        StandardButton = mw_mod.QMessageBox.StandardButton
        Icon = mw_mod.QMessageBox.Icon

        @staticmethod
        def question(*_a, **_k):
            return int(mw_mod.QMessageBox.StandardButton.Yes)

        @staticmethod
        def information(*_a, **_k):
            return int(mw_mod.QMessageBox.StandardButton.Ok)

    original_box = mw_mod.QMessageBox
    mw_mod.QMessageBox = _YesBox
    from lbamover.contract.enums import JobState

    try:
        w._on_start()
    finally:
        mw_mod.QMessageBox = original_box
    pump(app2, lambda: w.core.state in (JobState.DONE, JobState.FAILED, JobState.CANCELLED),
         timeout=40, label="执行完成")
    assert w.core.state is JobState.DONE, f"执行结束状态为 {w.core.state}"
    assert w.core.last_result is not None
    assert w.core.last_result.moved_ops > 0, "没有搬迁任何文件"

    # 进度卡与日志确实被驱动过
    assert w.progress.percent_label.text().endswith("%")
    assert "%" in w.progress.percent_label.text()

    # 数据校验（UI 侧的 _verify_demo 会自动跑一次，这里独立复核）
    from lbamover.engine.synth import apply_plan, verify

    after = apply_plan(w._demo_layout, w.core.plan)
    problems = verify(w._demo_device, after)
    assert not problems, f"UI 路径数据不一致：{problems[:2]}"

    w.close()
    return (
        f"{w.core.last_result.moved_ops} 个文件经 UI 驱动搬迁完成，"
        f"报告 {w._report.file_count} 个文件"
    )


def ui_manual_scope(app):
    """手动选择文件：只搬选中的，其余文件一个块都不许动。

    这是"手动模式"唯一有意义的验收标准：**没被选中的文件在执行后必须
    逐块完全一致**。只断言"选中的搬了"是不够的 —— 那样整卷模式也能通过。
    """
    from PySide6.QtWidgets import QApplication

    from lbamover.contract.enums import JobState, Strategy
    from lbamover.engine.synth import apply_plan, verify
    from lbamover.ui.app import build_app

    a, w = build_app(["--demo"])
    w.show()
    a.processEvents()
    pump(a, lambda: w._volume is not None, label="演示卷")

    # 切到手动范围 + 扫描
    w.scope_panel.set_manual(True)
    w._on_scan()
    pump(a, lambda: w._report is not None, label="扫描")
    report = w._report
    frags = report.fragmented_files
    assert len(frags) >= 4, "合成卷碎片文件太少，无法验证范围"

    chosen = tuple(f.file_id for f in frags[:3])
    untouched = tuple(f for f in report.files if f.file_id not in chosen)
    w._selection = chosen
    w._refresh_scope_summary()
    w._strategy = Strategy.COALESCE

    # 预演必须只含选中的文件
    w.service.submit(_replan_command(Strategy.COALESCE, chosen))
    pump(a, lambda: w._plan is not None and w._plan.op_count > 0, label="预演")
    plan = w._plan
    assert {op.file_id for op in plan.ops} <= set(chosen), "预演里混进了没选中的文件"
    assert plan.op_count == len(chosen), f"选 {len(chosen)} 个却规划了 {plan.op_count} 个"

    # 未选中的块先拍快照，执行后逐块比对（整卷模式也会通过"选中的搬了"，
    # 但只有快照能证明"没选中的一个字节都没动"）
    snapshot = {
        blk: w._demo_device.read_blocks(blk, 1)
        for frag in untouched
        for ext in frag.extents
        for blk in range(ext.start, ext.end)
    }

    # 开始（确认框用桩点"是"）
    _answer_yes(w)
    w._on_start()
    pump(a, lambda: w.core.state in (JobState.DONE, JobState.FAILED, JobState.CANCELLED),
         timeout=40, label="执行")
    assert w.core.state is JobState.DONE, f"执行状态 {w.core.state}"
    result = w.core.last_result
    assert result is not None and result.moved_ops == len(chosen), (
        f"只该搬 {len(chosen)} 个，实际 {result.moved_ops if result else '?'}"
    )

    # 逐块校验：选中的按计划搬完，其余必须原样
    after = apply_plan(w._demo_layout, w.core.plan)
    problems = verify(w._demo_device, after)
    assert not problems, f"数据不一致：{problems[:2]}"

    for frag in untouched:
        for ext in frag.extents:
            for blk in range(ext.start, ext.end):
                got = w._demo_device.read_blocks(blk, 1)
                assert got == snapshot[blk], f"没选中的文件被动了：{frag.path} 块 {blk}"

    w.close()
    return f"只搬了 {len(chosen)} 个文件，另 {len(untouched)} 个逐块未变"


def _replan_command(strategy, file_ids):
    from lbamover.contract.commands import Replan

    return Replan(strategy, tuple(file_ids))


def _answer_yes(window) -> None:
    """把确认对话框换成"用户点了是"（返回 int 16384，和 PySide6 真实返回值一致）。"""
    import lbamover.ui.main_window as mw_mod

    box = mw_mod.QMessageBox

    class _Yes:
        StandardButton = box.StandardButton
        Icon = box.Icon

        @staticmethod
        def question(*_a, **_k):
            return int(box.StandardButton.Yes)

        @staticmethod
        def information(*_a, **_k):
            return int(box.StandardButton.Ok)

    mw_mod.QMessageBox = _Yes
    window._restore_messagebox = lambda: setattr(mw_mod, "QMessageBox", box)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="LBAMover 冒烟验证")
    ap.add_argument("--no-gui", action="store_true", help="跳过 GUI 部分")
    args = ap.parse_args(argv)

    print("=" * 68)
    print("LBAMover 冒烟验证")
    print("=" * 68)

    print("\n[1/4] 引擎流水线")
    check("引擎端到端（扫描→规划→执行→逐块校验）", engine_roundtrip)
    check("分块流水线与内存上界", memory_bound)
    check("重试与取消", retry_and_cancel)

    print("\n[2/4] 真机 NTFS 与保护层")
    check("MFT 解析（合成 NTFS 镜像 → 簇区间）", ntfs_mft_scan)
    check("保护策略拦截", protection_screens)
    check("未提权扫描（目录遍历 + 受限闸门）", restricted_scan)

    if not args.no_gui:
        print("\n[3/4] GUI 装配与驱动")
        import lbamover

        print(f"      版本 {lbamover.VERSION_DISPLAY}")

        def _ui():
            from PySide6.QtWidgets import QApplication

            app = QApplication.instance() or QApplication([])
            return ui_roundtrip(app)

        check("窗口构建 + 扫描 + 执行 + 校验", _ui)

        def _ui_scope():
            from PySide6.QtWidgets import QApplication

            app = QApplication.instance() or QApplication([])
            return ui_manual_scope(app)

        check("手动范围：只搬选中的文件", _ui_scope)
    else:
        print("\n[3/4] GUI 部分已跳过（--no-gui）")

    print("\n[4/4] 结果")
    failed = [r for r in RESULTS if not r[1]]
    print(f"  通过 {len(RESULTS) - len(failed)} / {len(RESULTS)}")
    if failed:
        for name, _, detail in failed:
            print(f"  [FAIL] {name}: {detail}")
        print("\n结论：FAIL")
        return 1
    print("\n结论：PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
