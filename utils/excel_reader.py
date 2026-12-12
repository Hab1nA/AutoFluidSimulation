"""
===============================================================================
Excel 读取工具 (Excel Reader)
读取 model_gen4.xlsx 中的构型参数表。
- 从第3行开始读取（跳过前2行表头）
- 第1列：构型名称（整数）
- 第2-5列：4个参数
===============================================================================
"""
from __future__ import annotations

import io
import os
from utils.logger import setup_logger

logger = setup_logger(__name__)

# Excel 参数列范围（第2-5列，共4个参数）
PARAM_COLUMN_RANGE = range(1, 5)

# 延迟导入 openpyxl，仅在函数被调用时才导入，避免在模块导入时失败
_openpyxl = None


def _import_openpyxl():
    """延迟导入 openpyxl 库"""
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


def _read_configs_from_workbook(wb) -> dict[int, list[float]]:
    """Read configs from an already-open workbook (path or in-memory bytes)."""
    ws = wb.active
    configs: dict[int, list[float]] = {}

    # 从第3行开始读取（openpyxl 行号从1开始）
    for row_index, row in enumerate(
        ws.iter_rows(min_row=3, values_only=True), start=3
    ):
        if all(cell is None for cell in row):
            # 只跳过真正的空行；中间空行不再截断后续构型。
            continue
        if row[0] is None:
            raise ValueError(f"Excel 第{row_index}行构型编号为空")
        try:
            config_name = int(row[0])  # 第1列：构型名称（整数）
            params = [float(row[i]) for i in PARAM_COLUMN_RANGE]  # 第2-5列：参数
        except (ValueError, TypeError, IndexError) as e:
            raise ValueError(
                f"Excel 第{row_index}行参数无效: {row!r}, 错误: {e}"
            ) from e
        if config_name in configs:
            raise ValueError(f"Excel 参数表存在重复构型编号: {config_name}")
        configs[config_name] = params
        logger.debug(f"[Excel] 读取构型 {config_name}: 参数 = {params}")
    return configs


def read_model_configs(excel_path: str) -> dict[int, list[float]]:
    """
    从 Excel 文件中读取所有构型的参数配置。

    Args:
        excel_path: Excel 文件的完整路径

    Returns:
        字典：{构型名称(整数): [参数1, 参数2, 参数3, 参数4]}

    Raises:
        FileNotFoundError: Excel 文件不存在
        ValueError: 数据格式错误
        ImportError: openpyxl 库未安装
    """
    if not os.path.exists(excel_path):
        raise FileNotFoundError(f"Excel 文件不存在: {excel_path}")

    openpyxl = _import_openpyxl()
    logger.info(f"[Excel] 正在读取 Excel 参数表: {excel_path}")

    wb = None
    try:
        wb = openpyxl.load_workbook(excel_path, data_only=True)
        configs = _read_configs_from_workbook(wb)
    finally:
        if wb is not None:
            wb.close()
    logger.info(f"[Excel] 成功读取 {len(configs)} 个构型配置")
    return configs


def read_model_configs_from_bytes(data: bytes) -> dict[int, list[float]]:
    """从内存中的 Excel 字节读取构型，用于设计表打开前快照校验。"""
    openpyxl = _import_openpyxl()
    wb = None
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
        return _read_configs_from_workbook(wb)
    finally:
        if wb is not None:
            wb.close()
