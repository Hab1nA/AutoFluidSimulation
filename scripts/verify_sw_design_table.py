"""验证 SolidWorks 链接设计表能否从 Excel 刷新构型。

只做检查：打开模型、读取/刷新设计表、比较构型集合、关闭文档；
不会保存 .SLDPRT，也不会导出 STEP。

用法（在仓库根目录，Windows + SolidWorks 环境）：

    .venv\\Scripts\\python.exe scripts\\verify_sw_design_table.py
    .venv\\Scripts\\python.exe scripts\\verify_sw_design_table.py --update
    .venv\\Scripts\\python.exe scripts\\verify_sw_design_table.py --model <副本.SLDPRT> --excel <表.xlsx>

默认从 autofluid_config.toml 的 spica worker paths 读取 sw_model / excel。
脚本会修改 SolidWorks 的“过期链接设计表更新”首选项，并在结束时恢复。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import pythoncom
import win32com.client

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from utils.excel_reader import read_model_configs  # noqa: E402


def _default_sw_paths() -> tuple[str, str]:
    """从 daemon 单一配置的 spica worker 路径中读取默认模型和 Excel。"""
    try:
        from autofluid.core.config import load_config

        config = load_config()
        for worker in config.workers:
            if "sw_model" in worker.paths or "excel" in worker.paths:
                return worker.paths.get("sw_model", ""), worker.paths.get("excel", "")
    except Exception as exc:
        print(f"[警告] 读取 autofluid_config.toml 失败: {exc}", file=sys.stderr)
    return "", ""

_SW_PREF_UPDATE_OUT_OF_DATE_LINKED_DESIGN_TABLE = 214
_SW_UPDATE_DESIGN_TABLE_MODEL = 1
_SW_UPDATE_DESIGN_TABLE_ALL = 2


def _document_type(model_path: str) -> int:
    return 2 if model_path.lower().endswith(".sldasm") else 1


def _com_attribute(obj, name: str):
    """Read a COM property/method without calling property-returned dispatch proxies."""
    getter = getattr(obj, name, None)
    if getter is None or not callable(getter):
        return getter
    try:
        return getter()
    except Exception as exc:
        text = str(exc)
        if "-2147352573" in text or "找不到成员" in text or "member not found" in text.lower():
            return getter
        raise


def _config_names(doc) -> set[str]:
    raw = _com_attribute(doc, "GetConfigurationNames")
    if not isinstance(raw, (tuple, list, set)):
        return set()
    return {str(name) for name in raw if name is not None}


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify SolidWorks linked design table refresh")
    default_model, default_excel = _default_sw_paths()
    parser.add_argument("--model", default=default_model)
    parser.add_argument("--excel", default=default_excel)
    parser.add_argument("--update", action="store_true", help="调用 UpdateTable(All) 后再比较")
    parser.add_argument("--visible", action="store_true", help="显示 SolidWorks 窗口")
    parser.add_argument(
        "--allow-empty-excel",
        action="store_true",
        help="Excel 为空时仍打开模型做 API 探测（不导出、不保存）",
    )
    args = parser.parse_args()

    if not args.model or not os.path.exists(args.model):
        print(f"模型不存在: {args.model}", file=sys.stderr)
        return 2
    if not args.excel or not os.path.exists(args.excel):
        print(f"Excel 不存在: {args.excel}", file=sys.stderr)
        return 2

    expected = {str(name) for name in read_model_configs(args.excel)}
    print(f"Excel 构型数: {len(expected)}")
    if not expected and not args.allow_empty_excel:
        print("Excel 没有构型数据，无法验证", file=sys.stderr)
        return 2
    if not expected:
        print("Excel 为空：仅探测设计表 API，不做构型集合校验")

    pythoncom.CoInitialize()
    app = None
    doc = None
    previous_pref = None
    try:
        try:
            app = win32com.client.GetActiveObject("SldWorks.Application")
        except Exception:
            app = win32com.client.Dispatch("SldWorks.Application")
        try:
            app.Visible = args.visible
        except Exception:
            pass

        previous_pref = app.GetUserPreferenceIntegerValue(
            _SW_PREF_UPDATE_OUT_OF_DATE_LINKED_DESIGN_TABLE
        )
        app.SetUserPreferenceIntegerValue(
            _SW_PREF_UPDATE_OUT_OF_DATE_LINKED_DESIGN_TABLE,
            _SW_UPDATE_DESIGN_TABLE_MODEL,
        )

        try:
            existing = app.GetOpenDocumentByName(args.model)
        except Exception:
            existing = None
        if existing is not None:
            try:
                dirty = existing.GetSaveFlag()
            except Exception:
                dirty = False
            if dirty is True or dirty == 1:
                print(
                    "模型在 SolidWorks 中有未保存修改；请先保存或关闭，探测已中止",
                    file=sys.stderr,
                )
                return 3
            try:
                app.CloseDoc(str(_com_attribute(existing, "GetTitle")))
                print("已关闭同一模型的已打开文档")
            except Exception as exc:
                print(f"关闭已打开文档失败: {exc}", file=sys.stderr)
                return 3

        errors = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
        warnings = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
        doc = app.OpenDoc6(
            args.model,
            _document_type(args.model),
            1,  # swOpenDocOptions_Silent
            "",
            errors,
            warnings,
        )
        if doc is None:
            print(f"OpenDoc6 失败: errors={errors.value} warnings={warnings.value}", file=sys.stderr)
            return 1
        print(f"OpenDoc6: errors={errors.value} warnings={warnings.value}")

        design_table = _com_attribute(doc, "GetDesignTable")
        if design_table is None:
            print("模型没有设计表", file=sys.stderr)
            return 1

        try:
            print(f"SourceType={int(design_table.SourceType)} (2=FromFile, 3=Linked)")
        except Exception:
            pass
        try:
            print(f"FileName={design_table.FileName!r}")
        except Exception:
            pass
        try:
            print(f"LinkToFile={design_table.LinkToFile!r}")
        except Exception:
            pass
        try:
            print(f"Updatable={design_table.Updatable!r}")
        except Exception:
            pass
        try:
            _com_attribute(design_table, "EditFeature")
            design_table.Updatable = False
            updated = _com_attribute(design_table, "UpdateFeature")
            print(f"Updatable=False UpdateFeature={updated!r}")
            print(f"Updatable 回读={_com_attribute(design_table, 'Updatable')!r}")
        except Exception as exc:
            print(f"设置 Updatable=False 失败: {exc}", file=sys.stderr)

        before = _config_names(doc)
        print(f"模型构型数（更新前）: {len(before)}")

        if args.update and expected:
            try:
                ok = design_table.UpdateTable(_SW_UPDATE_DESIGN_TABLE_ALL, True)
                print(f"UpdateTable(All) => {ok}")
            except Exception as exc:
                print(f"UpdateTable 异常: {exc}", file=sys.stderr)
        elif args.update:
            print("Excel 为空，跳过 UpdateTable")

        after = _config_names(doc)
        print(f"模型构型数（更新后）: {len(after)}")
        if not expected:
            print("仅 API 探测完成（Excel 为空，未做构型校验）")
            return 0
        missing = expected - after
        extra = after - expected
        if missing:
            print(f"缺少 Excel 构型 {len(missing)} 个: {sorted(missing)[:20]}", file=sys.stderr)
        if extra:
            print(f"模型多出构型 {len(extra)} 个: {sorted(extra)[:20]}")
        if missing:
            return 1
        print("设计表构型校验通过")
        return 0
    finally:
        if app is not None and doc is not None:
            try:
                app.CloseDoc(str(_com_attribute(doc, "GetTitle")))
            except Exception:
                pass
        if app is not None and previous_pref is not None:
            try:
                app.SetUserPreferenceIntegerValue(
                    _SW_PREF_UPDATE_OUT_OF_DATE_LINKED_DESIGN_TABLE,
                    previous_pref,
                )
            except Exception:
                pass
        pythoncom.CoUninitialize()


if __name__ == "__main__":
    raise SystemExit(main())
