"""Excel parsing utilities for annealing record sheets."""

from io import BytesIO
from typing import Any, Dict, List, Tuple

import pandas as pd

# Fixed cell zones (row_start, row_end_exclusive, col_index) in each numeric sheet
EXTRACT_ZONES: List[Tuple[int, int, int]] = [
    (6, 21, 2),
    (6, 21, 6),
    (6, 21, 10),
    (32, 47, 2),
    (32, 47, 6),
    (32, 47, 10),
]

INVALID_TOKENS = {"NAN", "NONE", "", "N/A", "NA", "-"}


def normalize_roll_id(raw_value: str) -> str:
    """Normalize a roll ID string for Firestore document ID usage."""
    cleaned = str(raw_value).strip().upper()
    if cleaned in INVALID_TOKENS:
        return ""
    return cleaned.replace("/", "_").replace("\\", "_")


def extract_ids_from_sheet(df: pd.DataFrame) -> List[str]:
    """Extract unique normalized roll IDs from the defined zones of a sheet DataFrame."""
    found_ids = set()
    rows_len = len(df)
    cols_len = len(df.columns)

    for rs, re, c in EXTRACT_ZONES:
        if c >= cols_len:
            continue
        for r in range(rs, min(re, rows_len)):
            safe_rid = normalize_roll_id(df.iat[r, c])
            if safe_rid:
                found_ids.add(safe_rid)

    return sorted(found_ids)


def parse_excel_incremental(file_bytes: bytes, last_sheet_num: int) -> Dict[str, Any]:
    """Parse an uploaded Excel workbook and collect sheets newer than last_sheet_num."""
    df_dict = pd.read_excel(BytesIO(file_bytes), sheet_name=None, header=None, dtype=str)

    preview_rows: List[Dict[str, Any]] = []
    pending_writes: Dict[str, List[str]] = {}
    max_sheet_processed = last_sheet_num

    # Process numeric sheets in ascending order for clean display
    numeric_sheets: List[Tuple[int, pd.DataFrame]] = []
    for sheet_name, df in df_dict.items():
        name_str = str(sheet_name).strip()
        if not name_str.isdigit():
            continue
        sheet_int = int(name_str)
        if sheet_int <= last_sheet_num:
            continue
        numeric_sheets.append((sheet_int, df))

    numeric_sheets.sort(key=lambda item: item[0])

    for sheet_int, df in numeric_sheets:
        extracted_ids = extract_ids_from_sheet(df)
        if extracted_ids:
            pending_writes[str(sheet_int)] = extracted_ids
            preview_rows.append(
                {
                    "sheet": sheet_int,
                    "count": len(extracted_ids),
                    "sample_ids": extracted_ids[:5],
                    "has_more": len(extracted_ids) > 5,
                }
            )
            if sheet_int > max_sheet_processed:
                max_sheet_processed = sheet_int

    total_updates = sum(row["count"] for row in preview_rows)

    return {
        "last_sheet": last_sheet_num,
        "max_sheet_processed": max_sheet_processed,
        "total_updates": total_updates,
        "new_sheet_count": len(preview_rows),
        "preview": preview_rows,
        "pending_writes": pending_writes,
    }
