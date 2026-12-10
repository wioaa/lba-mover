# 第三方组件与许可证

LBAMover 自身以 **GPL-3.0-or-later** 授权（见 `LICENSE`）。下文的组件随
`dist/LBAMover/` 发行包一起分发，各自适用其原始许可证；`licenses/` 目录收录了
大部分许可证全文。

| 组件 | 版本 | 许可证 | 在包内的位置 |
| --- | --- | --- | --- |
| PySide6 / Qt 6 | 6.12.0 | LGPL-3.0（Qt 官方为 LGPL-3.0-only） | `_internal/PySide6/`、`_internal/PySide6/Qt6*.dll`、`_internal/PySide6/plugins/` |
| shiboken6 | 与 PySide6 同版 | LGPL-3.0 | `_internal/shiboken6/` |
| CPython | 3.13 | PSF-2.0 | `_internal/python313.dll`、标准库 `.pyd`/`.dll` |
| OpenSSL | 3.5.7 | Apache-2.0 | `_internal/libcrypto-3-x64.dll`、`_internal/libssl-3-x64.dll` |
| PyInstaller 引导程序 | 6.x | GPL-2.0-or-later + 启动器例外 | 嵌入在 `LBAMover.exe` / `LBAMover-cli.exe` 中 |
| Microsoft Visual C++ 运行库 | 随 Python 3.13 | Microsoft 可再发行组件条款 | `_internal/VCRUNTIME140*.dll`、`_internal/MSVCP140*.dll` 等 |

## Qt / PySide6（LGPL-3.0）

- Qt 以 **动态链接** 方式使用：`Qt6*.dll` 原样放在 `_internal/PySide6/`，
  未做静态链接、未修改。
- 你可以用**自己编译或从别处获得的**同版本 Qt 6 DLL 替换上述文件，程序仍可
  运行——这是 LGPL-3.0 对"允许用户替换库"的要求，本项目的 DLL 布局没有对此
  设置障碍。
- Qt 源码：<https://code.qt.io/cgit/qt/>；PySide6/shiboken6 源码：
  <https://code.qt.io/cgit/pyside/pyside-setup.git/>。
  Qt 6.12.0 官方源码包：<https://download.qt.io/official_releases/QtForPython/>。
- Qt 内部还打包了若干第三方组件（zlib、libpng、FreeType、HarfBuzz 等），
  它们随 PySide6 轮子按各自许可证分发；完整清单见 PySide6 包内 `LICENSES/`
  目录（<https://pypi.org/project/PySide6/>）。
- 许可证全文：`licenses/LGPL-3.0.txt`。

## CPython（PSF-2.0）

`python313.dll` 与运行时来自官方 CPython 3.13，按 Python Software Foundation
License 2.0 分发。许可证全文：`licenses/PSF-2.0.txt`；
<https://docs.python.org/3/license.html>。

## OpenSSL（Apache-2.0）

`libcrypto-3-x64.dll` / `libssl-3-x64.dll` 为 OpenSSL 3.5.7 的官方 Windows
构建，按 Apache License 2.0 分发。许可证全文：`licenses/Apache-2.0.txt`；
<https://www.openssl.org/source/license.html>。

## PyInstaller 引导程序

两个 exe 内嵌了 PyInstaller 的引导程序（bootloader）。PyInstaller 以
GPL-2.0-or-later 授权，并附带"打包出的程序不受 GPL 传染"的启动器例外；
本项目的 GPL-3.0-or-later 授权与之一致。条款全文：`licenses/PyInstaller.txt`；
源码：<https://github.com/pyinstaller/pyinstaller>。

## Microsoft Visual C++ 运行库

`VCRUNTIME140*.dll`、`MSVCP140*.dll`、`ucrtbase.dll` 等随 CPython 一同分发，
适用 Microsoft 可再发行组件许可条款：
<https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist>。

## 说明

- 源码仓库：<https://github.com/wioaa/lba-mover>。GPL-3.0-or-later 下的对应
  源码即该仓库的当前提交；如仓库日后不可访问，可向作者索取源码副本。
- 本文档按组件实际情况编写（Qt 为 LGPL-3.0，OpenSSL 3.x 为 Apache-2.0）；
  不是法律意见，商业分发前建议自行复核。
