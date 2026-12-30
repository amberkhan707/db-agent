"""Spreadsheet-safe UTF-8 export with a hard limit on complete records."""
import csv
from dataclasses import dataclass
from io import StringIO

from backend.tools.historian import Cell, TableResult, _size


class ResultTooWide(ValueError):
    """The header or first complete record cannot fit."""


@dataclass(frozen=True, repr=False)
class Export:
    table: TableResult
    content: bytes | None


def _spreadsheet_cell(cell: Cell) -> Cell:
    # Treat spreadsheet formulas as text. Real negative numeric values stay numeric.
    if isinstance(cell, str) and (cell.startswith(("\t", "\r", "\n"))
            or cell.lstrip().lstrip("\ufeff").lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))):
        return "'" + cell
    return cell


def export_table(data: TableResult, max_bytes: int) -> Export:
    data = TableResult.model_validate(data)
    if type(max_bytes) is not int or not 1 <= max_bytes <= 2_000_000:
        raise ValueError("Invalid CSV byte limit")
    buf = StringIO(newline="")
    writer = csv.writer(buf, quoting=csv.QUOTE_NOTNULL, lineterminator="\r\n")

    def encode(row):
        buf.seek(0)
        buf.truncate()
        writer.writerow(_spreadsheet_cell(cell) for cell in row)
        return buf.getvalue().encode("utf-8")

    output = bytearray(encode(data.columns))
    if len(output) > max_bytes:
        raise ResultTooWide("header_limit")
    kept = 0
    for row in data.rows:
        encoded = encode(row)
        if len(output) + len(encoded) > max_bytes:
            break
        output.extend(encoded)
        kept += 1
    if not kept and (data.rows or data.truncated):
        raise ResultTooWide("record_limit")
    rows = data.rows[:kept]
    reason = "csv_limit" if kept < len(data.rows) else data.limit_reason
    size = 2 + _size(data.columns) + sum(1 + _size(row) for row in rows)
    table = TableResult(columns=data.columns, rows=rows, payload_bytes=size,
                        truncated=data.truncated or kept < len(data.rows), limit_reason=reason)
    return Export(table, bytes(output))
