"""Excel 参数表读取（供 SolidWorks 设计表校验等保留领域模块使用）。

完整流水线参数读取由 `autofluid.core.table` 按 daemon 配置 schema 完成；
本模块只负责从 Excel 提取构型键集合，列数不固定。
"""

from __future__ import annotations

import io
import os
from typing import Any

_openpyxl = None


def _import_openpyxl():
    global _openpyxl
    if _openpyxl is not None:
        return _openpyxl
    try:
        import openpyxl as op
        _openpyxl = op
    except ImportError as e:
        raise ImportError(
            "openpyxl 库未安装，请运行：pip install openpyxl"
        ) from e
    return _openpyxl


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _normalize_key(value: Any) -> str:
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return str(value)
    return str(value).strip()


def _read_configs_from_workbook(wb: Any) -> dict[str, list[float]]:
    ws = wb.active
    configs: dict[str, list[float]] = {}
    for row_index, row in enumerate(
        ws.iter_rows(min_row=3, values_only=True), start=3
    ):
        if all(_is_blank(cell) for cell in row):
            continue
        if _is_blank(row[0]):
            raise ValueError(f"Excel 第{row_index}行构型编号为空")
        key = _normalize_key(row[0])
        if key in configs:
            raise ValueError(f"Excel 参数表存在重复构型编号: {key}")
        params: list[float] = []
        for cell in row[1:]:
            if _is_blank(cell):
                continue
            try:
                params.append(float(cell))
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Excel 第{row_index}行参数无效: {cell!r}, 错误: {exc}"
                ) from exc
        configs[key] = params
    if not configs:
        raise ValueError("Excel 参数表中没有可用构型")
    return configs


def read_model_configs(excel_path: str) -> dict[str, list[float]]:
    """从 Excel 文件读取所有构型。"""
    if not os.path.exists(excel_path):
        raise FileNotFoundError(f"Excel 文件不存在: {excel_path}")
    openpyxl = _import_openpyxl()
    wb = None
    try:
        wb = openpyxl.load_workbook(excel_path, data_only=True, read_only=True)
        return _read_configs_from_workbook(wb)
    finally:
        if wb is not None:
            wb.close()


def read_model_configs_from_bytes(data: bytes) -> dict[str, list[float]]:
    """从内存中的 Excel 字节读取构型，用于设计表打开前快照校验。"""
    openpyxl = _import_openpyxl()
    wb = None
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
        return _read_configs_from_workbook(wb)
    finally:
        if wb is not None:
            wb.close()
