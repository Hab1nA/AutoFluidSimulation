"""Schema-driven parameter table reader (Excel / CSV)."""

from __future__ import annotations

import csv
import hashlib
import io
from dataclasses import dataclass
from typing import Any

from autofluid.core.config import TableColumn, TableSettings, resolve_path


class TableError(ValueError):
    """Raised when the configuration table cannot be parsed."""


@dataclass(frozen=True)
class TableData:
    """Parsed table rows and source hash."""

    configs: dict[str, dict[str, Any]]
    table_hash: str

    @property
    def config_keys(self) -> list[str]:
        return list(self.configs.keys())


def read_table(spec: TableSettings, base_dir: str) -> TableData:
    """Read the configured table into `{config_key: {param_name: value}}`."""
    source_path = resolve_path(spec.source, base_dir)
    try:
        with open(source_path, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        raise TableError(f"无法读取参数表: {source_path}: {exc}") from exc
    table_hash = hashlib.sha256(raw).hexdigest()

    suffix = source_path.lower().rsplit(".", 1)[-1] if "." in source_path else ""
    if suffix in {"xlsx", "xlsm"}:
        rows = _read_xlsx_rows(raw, spec, source_path)
    elif suffix == "csv":
        rows = _read_csv_rows(raw, spec, source_path)
    else:
        raise TableError(f"不支持的参数表格式: {source_path}（仅支持 xlsx/xlsm/csv）")

    configs: dict[str, dict[str, Any]] = {}
    for row_number, row in rows:
        if all(_is_blank(cell) for cell in row):
            continue
        key_value = _cell_at(row, spec.key_column)
        if _is_blank(key_value):
            raise TableError(f"参数表第{row_number}行构型键为空")
        key = _normalize_key(key_value)
        if key in configs:
            raise TableError(f"参数表存在重复构型键: {key}")
        params = {
            column.name: _convert_value(_cell_at(row, column.column), column, row_number)
            for column in spec.columns
        }
        configs[key] = params

    if not configs:
        raise TableError(f"参数表中没有可用构型: {source_path}")
    return TableData(configs=configs, table_hash=table_hash)


def _read_xlsx_rows(
    raw: bytes, spec: TableSettings, source_path: str
) -> list[tuple[int, tuple[Any, ...]]]:
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover - dependency installed
        raise TableError("openpyxl 未安装，无法读取 Excel 参数表") from exc
    workbook = openpyxl.load_workbook(
        io.BytesIO(raw), data_only=True, read_only=True
    )
    try:
        if spec.sheet:
            if spec.sheet not in workbook.sheetnames:
                raise TableError(
                    f"参数表缺少工作表 {spec.sheet!r}: {source_path}"
                )
            worksheet = workbook[spec.sheet]
        else:
            worksheet = workbook.active
        rows: list[tuple[int, tuple[Any, ...]]] = []
        for row_number, row in enumerate(worksheet.iter_rows(values_only=True), start=1):
            if row_number <= spec.header_rows:
                continue
            rows.append((row_number, tuple(row)))
        return rows
    finally:
        workbook.close()


def _read_csv_rows(
    raw: bytes, spec: TableSettings, source_path: str
) -> list[tuple[int, tuple[Any, ...]]]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise TableError(f"CSV 参数表必须是 UTF-8 编码: {source_path}") from exc
    reader = csv.reader(io.StringIO(text))
    rows: list[tuple[int, tuple[Any, ...]]] = []
    for row_number, row in enumerate(reader, start=1):
        if row_number <= spec.header_rows:
            continue
        rows.append((row_number, tuple(row)))
    return rows


def _cell_at(row: tuple[Any, ...], column: int) -> Any:
    index = column - 1
    if index < 0 or index >= len(row):
        return None
    return row[index]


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


def _convert_value(value: Any, column: TableColumn, row_number: int) -> Any:
    if _is_blank(value):
        raise TableError(f"参数表第{row_number}行参数 {column.name} 为空")
    try:
        if column.type == "str":
            return str(value)
        if column.type == "int":
            numeric = float(value)
            if not numeric.is_integer():
                raise ValueError(f"{value!r} 不是整数")
            return int(numeric)
        return float(value)
    except (TypeError, ValueError) as exc:
        raise TableError(
            f"参数表第{row_number}行参数 {column.name} 无效: {value!r} ({exc})"
        ) from exc
