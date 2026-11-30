import csv
import datetime
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Set, Tuple
from dateutil import parser as date_parser

logger = logging.getLogger(__name__)

# Extensions associated with Class A (Tabular)
TABULAR_EXTS = {".csv", ".tsv", ".tab", ".xlsx", ".xls", ".parquet", ".json"}
# Extensions associated with Class B1 (Documents)
DOCUMENT_EXTS = {".pdf", ".docx", ".doc", ".txt", ".md", ".markdown", ".rst"}

# Complete mapping from file extension to frontend Data Format option names
DATA_FORMAT_MAPPINGS: Dict[str, str] = {
    ".csv": "CSV",
    ".tsv": "TSV / Tab-separated values",
    ".tab": "TSV / Tab-separated values",
    ".json": "JSON",
    ".jsonl": "JSONL / Newline-delimited JSON",
    ".xlsx": "Excel (.xlsx, .xls)",
    ".xls": "Excel (.xlsx, .xls)",
    ".parquet": "Parquet",
    ".hdf5": "HDF5",
    ".h5": "HDF5",
    ".netcdf": "NetCDF",
    ".nc": "NetCDF",
    ".xml": "XML",
    ".sqlite": "SQLite / Database files",
    ".sqlite3": "SQLite / Database files",
    ".db": "SQLite / Database files",
    ".mat": "MATLAB (.mat)",
    ".rdata": "RData / RDS",
    ".rds": "RData / RDS",
    ".geojson": "GeoJSON / Shapefile",
    ".shp": "GeoJSON / Shapefile",
    ".jpg": "Images (JPEG, PNG, TIFF, etc.)",
    ".jpeg": "Images (JPEG, PNG, TIFF, etc.)",
    ".png": "Images (JPEG, PNG, TIFF, etc.)",
    ".tif": "Images (JPEG, PNG, TIFF, etc.)",
    ".tiff": "Images (JPEG, PNG, TIFF, etc.)",
    ".bmp": "Images (JPEG, PNG, TIFF, etc.)",
    ".webp": "Images (JPEG, PNG, TIFF, etc.)",
    ".gif": "Images (JPEG, PNG, TIFF, etc.)",
    ".wav": "Audio (WAV, MP3, FLAC, etc.)",
    ".mp3": "Audio (WAV, MP3, FLAC, etc.)",
    ".flac": "Audio (WAV, MP3, FLAC, etc.)",
    ".mp4": "Video (MP4, AVI, etc.)",
    ".avi": "Video (MP4, AVI, etc.)",
    ".mov": "Video (MP4, AVI, etc.)",
    ".pdf": "PDF / Document files",
    ".docx": "PDF / Document files",
    ".doc": "PDF / Document files",
    ".txt": "Plain text / Markdown",
    ".md": "Plain text / Markdown",
    ".markdown": "Plain text / Markdown",
    ".rst": "Plain text / Markdown",
    ".zip": "ZIP / Compressed archives",
    ".tar": "ZIP / Compressed archives",
    ".gz": "ZIP / Compressed archives",
    ".7z": "ZIP / Compressed archives",
    ".rar": "ZIP / Compressed archives",
}

# Image extensions for characteristic detection
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp", ".gif"}

# Regex patterns for detecting spatial columns
SPATIAL_COL_PATTERN = re.compile(
    r"^(lat|latitude|lon|lng|long|longitude|wkt|geom|geometry|coord|coordinates|easting|northing)$",
    re.IGNORECASE,
)

# Regex patterns for detecting geographic entity columns
GEOGRAPHIC_COL_PATTERN = re.compile(
    r"(district|region|zone|woreda|kebele|city|country|location|state|province|town|village|admin1|admin2)",
    re.IGNORECASE,
)

# Regex patterns for detecting date/time columns
DATE_COL_PATTERN = re.compile(
    r"(date|time|timestamp|datetime|year|month|day|period|epoch)",
    re.IGNORECASE,
)

# Regex patterns for identifying personal/sensitive columns (for user hints only)
SENSITIVE_COL_PATTERN = re.compile(
    r"(^|[_.-])(name|full_name|first_name|last_name|phone|mobile|telephone|email|national_id|id_number|passport|ssn|patient_id|patient_name|mrn|medical_record|credit_card|kebele_id)($|[_.-])",
    re.IGNORECASE,
)


def map_file_to_data_format(filename: str) -> str:
    """Map a single filename to its standardized Data Format option string."""
    ext = os.path.splitext(filename)[1].lower()
    return DATA_FORMAT_MAPPINGS.get(ext, "Other")


def detect_data_formats(filenames: List[str]) -> Tuple[List[str], Dict[str, str]]:
    """Detect distinct Data Format options across all files in a proposal.

    Returns:
        (sorted_format_list, evidence_dict)
    """
    formats_map: Dict[str, List[str]] = {}
    for fn in filenames:
        fmt = map_file_to_data_format(fn)
        if fmt not in formats_map:
            formats_map[fmt] = []
        formats_map[fmt].append(os.path.basename(fn))

    result_formats = list(formats_map.keys())
    evidence_dict: Dict[str, str] = {}
    for fmt, files in formats_map.items():
        sample_files = files[:3]
        evidence_dict[fmt] = f"from file extension(s): {', '.join(sample_files)}"

    return result_formats, evidence_dict


def detect_dataset_characteristics(
    level: str,
    filenames: List[str],
    column_names: List[str],
    has_date_col: bool = False,
    has_numeric_col: bool = False,
    sample_rows: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[str], Dict[str, str]]:
    """Determine Dataset Characteristics using plain deterministic code rules.

    Rules:
    - Tabular for level A (or tabular extensions)
    - Textual for level B1 (or document extensions)
    - Image for images
    - Time-Series if date column and numeric column exist
    - Spatial / GIS if latitude/longitude columns or geojson/shp
    """
    characteristics: List[str] = []
    evidence: Dict[str, str] = {}

    exts = [os.path.splitext(fn)[1].lower() for fn in filenames]

    # Tabular
    is_tabular = level == "A" or any(e in TABULAR_EXTS for e in exts)
    if is_tabular:
        characteristics.append("Tabular")
        evidence["Tabular"] = f"from level A tabular structure ({len(column_names)} columns detected)"

    # Textual
    is_textual = level == "B1" or any(e in DOCUMENT_EXTS for e in exts)
    if is_textual:
        characteristics.append("Textual")
        evidence["Textual"] = "from document/narrative text content"

    # Image
    is_image = any(e in IMAGE_EXTS for e in exts)
    if is_image:
        characteristics.append("Image")
        evidence["Image"] = "from image media file format"

    # Time-Series: check date column AND numeric column
    date_cols_found = [c for c in column_names if DATE_COL_PATTERN.search(c)]
    if not has_date_col and date_cols_found:
        has_date_col = True

    if has_date_col and has_numeric_col:
        characteristics.append("Time-Series")
        date_col_desc = date_cols_found[0] if date_cols_found else "detected date column"
        evidence["Time-Series"] = f"from date column '{date_col_desc}' and numeric variables"

    # Spatial / GIS: check coordinate columns or geojson/shp
    spatial_cols = [c for c in column_names if SPATIAL_COL_PATTERN.search(c) or "latitude" in c.lower() or "longitude" in c.lower()]
    is_spatial = bool(spatial_cols) or any(e in {".geojson", ".shp"} for e in exts)
    if is_spatial:
        characteristics.append("Spatial / GIS")
        if spatial_cols:
            evidence["Spatial / GIS"] = f"from coordinate columns: {', '.join(spatial_cols[:3])}"
        else:
            evidence["Spatial / GIS"] = "from spatial geospatial format (.geojson/.shp)"

    return characteristics, evidence


def _try_parse_date(val: Any) -> Optional[datetime.date]:
    """Parse a date value safely. Returns datetime.date or None."""
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in ("na", "nan", "null", "none", "-", "n/a", "unknown"):
        return None

    # Filter out pure small integers or floats that aren't years
    if s.isdigit():
        if len(s) == 4:
            y = int(s)
            if 1900 <= y <= 2100:
                return datetime.date(y, 1, 1)
        return None

    # Fast ISO check: YYYY-MM-DD
    iso_match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if iso_match:
        try:
            return datetime.date(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3)))
        except ValueError:
            pass

    # Use dateutil parser
    try:
        dt = date_parser.parse(s, fuzzy=False)
        if 1900 <= dt.year <= 2100:
            return dt.date()
    except Exception:
        pass

    return None


def extract_temporal_coverage(
    column_names: List[str],
    rows_or_df: Any,
) -> Tuple[Optional[str], Optional[str]]:
    """Earliest and latest value of a detected date column, only if > 90% of values parse.

    Returns:
        (coverage_string, evidence_string) or (None, None)
    """
    candidate_cols = [c for c in column_names if DATE_COL_PATTERN.search(c)]
    if not candidate_cols:
        candidate_cols = column_names[:10]  # Try leading columns if no explicit date name

    for col in candidate_cols:
        values: List[Any] = []
        # Support pandas DataFrame
        if hasattr(rows_or_df, "columns") and col in rows_or_df.columns:
            values = list(rows_or_df[col].dropna())
        elif isinstance(rows_or_df, list):
            for row in rows_or_df:
                if isinstance(row, dict) and col in row:
                    v = row[col]
                    if v is not None and str(v).strip():
                        values.append(v)
                elif isinstance(row, (list, tuple)):
                    try:
                        idx = column_names.index(col)
                        if idx < len(row):
                            v = row[idx]
                            if v is not None and str(v).strip():
                                values.append(v)
                    except ValueError:
                        pass

        if not values or len(values) < 2:
            continue

        parsed_dates = []
        for v in values:
            parsed = _try_parse_date(v)
            if parsed is not None:
                parsed_dates.append(parsed)

        ratio = len(parsed_dates) / len(values)
        if ratio >= 0.90:
            min_date = min(parsed_dates)
            max_date = max(parsed_dates)

            # Check if all values were 4-digit years
            is_year_only = all(re.match(r"^\d{4}$", str(v).strip()) for v in values if str(v).strip())
            if is_year_only:
                if min_date.year == max_date.year:
                    coverage_str = str(min_date.year)
                else:
                    coverage_str = f"{min_date.year} - {max_date.year}"
            else:
                if min_date == max_date:
                    coverage_str = min_date.strftime("%Y-%m-%d")
                else:
                    coverage_str = f"{min_date.strftime('%Y-%m-%d')} to {max_date.strftime('%Y-%m-%d')}"

            pct_str = f"{int(ratio * 100)}%"
            evidence_str = f"from column '{col}' ({pct_str} valid dates, range: {coverage_str})"
            return coverage_str, evidence_str

    return None, None


def extract_geographic_coverage(
    column_names: List[str],
    rows_or_df: Any,
) -> Tuple[Optional[str], Optional[str]]:
    """Distinct values (max 10) from columns named like district, region, zone, woreda, kebele, city, country.

    Returns:
        (coverage_string, evidence_string) or (None, None)
    """
    candidate_cols = [c for c in column_names if GEOGRAPHIC_COL_PATTERN.search(c)]
    if not candidate_cols:
        return None, None

    for col in candidate_cols:
        raw_vals: List[Any] = []
        if hasattr(rows_or_df, "columns") and col in rows_or_df.columns:
            raw_vals = list(rows_or_df[col].dropna())
        elif isinstance(rows_or_df, list):
            for row in rows_or_df:
                if isinstance(row, dict) and col in row:
                    raw_vals.append(row[col])
                elif isinstance(row, (list, tuple)):
                    try:
                        idx = column_names.index(col)
                        if idx < len(row):
                            raw_vals.append(row[idx])
                    except ValueError:
                        pass

        # Clean and deduplicate while preserving order
        seen: Set[str] = set()
        distinct: List[str] = []
        for val in raw_vals:
            s = str(val).strip()
            if not s or s.lower() in ("na", "nan", "null", "none", "-", "n/a", "unknown"):
                continue
            key = s.lower()
            if key not in seen:
                seen.add(key)
                distinct.append(s)
            if len(distinct) >= 10:
                break

        if distinct:
            coverage_str = ", ".join(distinct)
            evidence_str = f"from column '{col}' ({len(distinct)} distinct values)"
            return coverage_str, evidence_str

    return None, None


def detect_sensitive_columns(column_names: List[str]) -> Tuple[List[str], Optional[str]]:
    """Identify column names that look personal for informational hints.

    Never fills sensitive_data_disclosure automatically.
    """
    sensitive_cols = [c for c in column_names if SENSITIVE_COL_PATTERN.search(c)]
    if sensitive_cols:
        hint = f"Column(s) {', '.join(sensitive_cols[:5])} may contain personal/identifying data. Please review."
        return sensitive_cols, hint
    return [], None


def _extract_excel_evidence(file_path: str, filename: str) -> Dict[str, Any]:
    """Extract evidence for Excel files: all sheet names, rows per sheet, and notes/readme sheet."""
    evidence: Dict[str, Any] = {
        "file": filename,
        "level": "A",
        "sheet_names": [],
        "sheets": {},
        "rows": 0,
        "columns": 0,
        "column_names": [],
        "numeric_summary": {},
        "missing_summary": {},
        "sample_rows": [],
        "readme_excerpt": None,
        "temporal_coverage": None,
        "temporal_coverage_evidence": None,
        "geographic_coverage": None,
        "geographic_coverage_evidence": None,
        "has_date_col": False,
        "has_numeric_col": False,
        "sensitive_columns_detected": [],
    }

    try:
        import pandas as pd

        xl = pd.ExcelFile(file_path)
        sheet_names = xl.sheet_names
        evidence["sheet_names"] = sheet_names

        notes_content: List[str] = []
        primary_df = None

        for sheet in sheet_names:
            try:
                # Read header and first 100 rows for each sheet
                df_sheet = pd.read_excel(xl, sheet_name=sheet, nrows=100)
                sheet_cols = [str(c).strip() for c in df_sheet.columns if str(c).strip()]
                evidence["sheets"][sheet] = {
                    "columns": sheet_cols[:30],
                    "rows": int(len(df_sheet)),
                    "sample_rows": df_sheet.head(5).to_dict(orient="records"),
                }

                # Check if this sheet is a notes / readme / documentation sheet
                is_notes_sheet = any(k in sheet.lower() for k in ("note", "readme", "info", "doc", "metadata", "dictionary"))
                if is_notes_sheet:
                    sheet_text_lines = []
                    for _, row in df_sheet.iterrows():
                        line_vals = [str(v).strip() for v in row.values if pd.notna(v) and str(v).strip()]
                        if line_vals:
                            sheet_text_lines.append(" ".join(line_vals))
                    if sheet_text_lines:
                        notes_content.append(f"--- Sheet '{sheet}' ---:\n" + "\n".join(sheet_text_lines[:20]))
                else:
                    if primary_df is None and not df_sheet.empty:
                        primary_df = df_sheet
            except Exception as sheet_err:
                logger.warning("Error reading sheet %s from %s: %s", sheet, filename, sheet_err)

        xl.close()

        if notes_content:
            evidence["readme_excerpt"] = "\n\n".join(notes_content)[:2500]

        if primary_df is not None:
            cols = [str(c).strip() for c in primary_df.columns if str(c).strip()]
            evidence["column_names"] = cols[:50]
            evidence["columns"] = len(cols)
            evidence["rows"] = int(len(primary_df))
            evidence["sample_rows"] = primary_df.head(5).to_dict(orient="records")

            # Numeric summary
            numeric_cols = primary_df.select_dtypes(include=["number"]).columns
            if len(numeric_cols) > 0:
                evidence["has_numeric_col"] = True
            for col in numeric_cols[:15]:
                series = primary_df[col].dropna()
                if not series.empty:
                    evidence["numeric_summary"][str(col)] = {
                        "min": float(series.min()),
                        "max": float(series.max()),
                    }

            # Date col
            date_cols = [c for c in cols if DATE_COL_PATTERN.search(c)]
            if date_cols:
                evidence["has_date_col"] = True

            # Temporal coverage (>90% parse)
            temp_cov, temp_ev = extract_temporal_coverage(cols, primary_df)
            evidence["temporal_coverage"] = temp_cov
            evidence["temporal_coverage_evidence"] = temp_ev

            # Geographic coverage
            geo_cov, geo_ev = extract_geographic_coverage(cols, primary_df)
            evidence["geographic_coverage"] = geo_cov
            evidence["geographic_coverage_evidence"] = geo_ev

            # Sensitive columns
            sens_cols, _ = detect_sensitive_columns(cols)
            evidence["sensitive_columns_detected"] = sens_cols

    except Exception as exc:
        logger.error("Error extracting Excel evidence from %s: %s", file_path, exc)

    return evidence


def _extract_tabular_evidence(file_path: str, filename: str) -> Dict[str, Any]:
    """Extract Class A evidence: columns, statistics, sample rows, and plain-code coverages."""
    ext = os.path.splitext(filename)[1].lower()
    if ext in {".xlsx", ".xls"}:
        return _extract_excel_evidence(file_path, filename)

    evidence: Dict[str, Any] = {
        "file": filename,
        "level": "A",
        "rows": 0,
        "columns": 0,
        "column_names": [],
        "numeric_summary": {},
        "missing_summary": {},
        "sample_rows": [],
        "readme_excerpt": None,
        "temporal_coverage": None,
        "temporal_coverage_evidence": None,
        "geographic_coverage": None,
        "geographic_coverage_evidence": None,
        "has_date_col": False,
        "has_numeric_col": False,
        "sensitive_columns_detected": [],
    }

    try:
        if ext in {".csv", ".tsv", ".tab"} or not ext:
            delimiter = "\t" if ext in {".tsv", ".tab"} else ","
            encoding = "utf-8"
            try:
                with open(file_path, "r", encoding="utf-8", errors="replace") as f:
                    sample = f.read(8192)
                    if sample and ext == ".csv":
                        try:
                            dialect = csv.Sniffer().sniff(sample)
                            delimiter = dialect.delimiter
                        except Exception:
                            delimiter = ","
            except Exception:
                encoding = "latin-1"

            rows_read: List[List[str]] = []
            total_rows = 0
            headers: List[str] = []

            with open(file_path, "r", encoding=encoding, errors="replace") as f:
                reader = csv.reader(f, delimiter=delimiter)
                for idx, row in enumerate(reader):
                    if idx == 0:
                        headers = [str(c).strip() for c in row if str(c).strip()]
                    else:
                        if idx <= 100:  # Read up to 100 rows for reliable coverage extraction
                            rows_read.append(row)
                        total_rows += 1

            evidence["columns"] = len(headers)
            evidence["column_names"] = headers[:50]
            evidence["rows"] = total_rows

            sample_dicts = []
            for r in rows_read[:5]:
                row_dict = {}
                for col_idx, col_name in enumerate(headers[:30]):
                    val = r[col_idx] if col_idx < len(r) else ""
                    row_dict[col_name] = val[:100]
                sample_dicts.append(row_dict)
            evidence["sample_rows"] = sample_dicts

            # Numeric summary
            numeric_stats = {}
            for col_idx, col_name in enumerate(headers[:30]):
                numeric_vals = []
                null_count = 0
                for r in rows_read:
                    if col_idx < len(r):
                        val_str = r[col_idx].strip()
                        if not val_str:
                            null_count += 1
                        else:
                            try:
                                numeric_vals.append(float(val_str))
                            except ValueError:
                                pass
                    else:
                        null_count += 1

                if numeric_vals:
                    evidence["has_numeric_col"] = True
                    numeric_stats[col_name] = {
                        "min": min(numeric_vals),
                        "max": max(numeric_vals),
                    }
                if null_count > 0:
                    evidence["missing_summary"][col_name] = null_count

            evidence["numeric_summary"] = numeric_stats

            # Date col
            date_cols = [c for c in headers if DATE_COL_PATTERN.search(c)]
            if date_cols:
                evidence["has_date_col"] = True

            # Temporal coverage (>90% parse)
            temp_cov, temp_ev = extract_temporal_coverage(headers, rows_read)
            evidence["temporal_coverage"] = temp_cov
            evidence["temporal_coverage_evidence"] = temp_ev

            # Geographic coverage
            geo_cov, geo_ev = extract_geographic_coverage(headers, rows_read)
            evidence["geographic_coverage"] = geo_cov
            evidence["geographic_coverage_evidence"] = geo_ev

            # Sensitive columns
            sens_cols, _ = detect_sensitive_columns(headers)
            evidence["sensitive_columns_detected"] = sens_cols

            return evidence

        elif ext == ".json":
            with open(file_path, "r", encoding="utf-8", errors="replace") as f:
                data = json.load(f)
            if isinstance(data, list) and data and isinstance(data[0], dict):
                headers = list(data[0].keys())
                evidence["columns"] = len(headers)
                evidence["column_names"] = headers[:50]
                evidence["rows"] = len(data)
                evidence["sample_rows"] = data[:5]

                temp_cov, temp_ev = extract_temporal_coverage(headers, data[:100])
                evidence["temporal_coverage"] = temp_cov
                evidence["temporal_coverage_evidence"] = temp_ev

                geo_cov, geo_ev = extract_geographic_coverage(headers, data[:100])
                evidence["geographic_coverage"] = geo_cov
                evidence["geographic_coverage_evidence"] = geo_ev

                sens_cols, _ = detect_sensitive_columns(headers)
                evidence["sensitive_columns_detected"] = sens_cols
            elif isinstance(data, dict):
                evidence["columns"] = len(data.keys())
                evidence["column_names"] = list(data.keys())[:50]
                evidence["rows"] = 1
                evidence["sample_rows"] = [dict(list(data.items())[:10])]
            return evidence

        # For parquet or other formats, attempt pandas
        try:
            import pandas as pd

            if ext == ".parquet":
                df = pd.read_parquet(file_path)
            else:
                df = pd.read_csv(file_path, nrows=100)

            cols = [str(c).strip() for c in df.columns[:50]]
            evidence["columns"] = int(len(df.columns))
            evidence["column_names"] = cols
            evidence["rows"] = int(len(df))
            evidence["sample_rows"] = df.head(5).to_dict(orient="records")

            numeric_cols = df.select_dtypes(include=["number"]).columns
            if len(numeric_cols) > 0:
                evidence["has_numeric_col"] = True
            for col in numeric_cols[:15]:
                series = df[col].dropna()
                if not series.empty:
                    evidence["numeric_summary"][str(col)] = {
                        "min": float(series.min()),
                        "max": float(series.max()),
                    }

            temp_cov, temp_ev = extract_temporal_coverage(cols, df)
            evidence["temporal_coverage"] = temp_cov
            evidence["temporal_coverage_evidence"] = temp_ev

            geo_cov, geo_ev = extract_geographic_coverage(cols, df)
            evidence["geographic_coverage"] = geo_cov
            evidence["geographic_coverage_evidence"] = geo_ev

            sens_cols, _ = detect_sensitive_columns(cols)
            evidence["sensitive_columns_detected"] = sens_cols

            return evidence

        except Exception as pd_err:
            logger.warning("Pandas tabular extraction fallback: %s", pd_err)

    except Exception as exc:
        logger.error("Error extracting tabular evidence from %s: %s", file_path, exc)

    return evidence


def _extract_document_evidence(file_path: str, filename: str) -> Dict[str, Any]:
    """Extract Class B1 evidence: leading text, headings, and README excerpt."""
    evidence: Dict[str, Any] = {
        "file": filename,
        "level": "B1",
        "leading_text": "",
        "headings": [],
        "word_count": 0,
        "readme_excerpt": None,
    }

    ext = os.path.splitext(filename)[1].lower()
    is_readme = "readme" in filename.lower()

    try:
        extracted_text = ""

        if ext == ".pdf":
            try:
                import pdfplumber

                with pdfplumber.open(file_path) as pdf:
                    pages_text = []
                    for page in pdf.pages[:5]:
                        t = page.extract_text()
                        if t:
                            pages_text.append(t)
                    extracted_text = "\n".join(pages_text)
            except Exception as pdf_err:
                logger.warning("pdfplumber failed (%s), trying pypdf...", pdf_err)
                try:
                    import pypdf

                    reader = pypdf.PdfReader(file_path)
                    pages_text = []
                    for page in reader.pages[:5]:
                        t = page.extract_text()
                        if t:
                            pages_text.append(t)
                    extracted_text = "\n".join(pages_text)
                except Exception as pypdf_err:
                    logger.error("pypdf also failed: %s", pypdf_err)

        elif ext in {".txt", ".md", ".markdown", ".rst"} or is_readme:
            for enc in ("utf-8", "latin-1"):
                try:
                    with open(file_path, "r", encoding=enc, errors="replace") as f:
                        extracted_text = f.read(10000)
                    break
                except Exception:
                    continue

        else:
            try:
                with open(file_path, "r", encoding="utf-8", errors="replace") as f:
                    extracted_text = f.read(5000)
            except Exception:
                extracted_text = ""

        clean_text = extracted_text.strip()
        evidence["leading_text"] = clean_text[:2500]
        words = clean_text.split()
        evidence["word_count"] = len(words)

        headings = []
        for line in clean_text.splitlines()[:50]:
            trimmed = line.strip()
            if trimmed.startswith("#") or (len(trimmed) < 80 and trimmed.isupper() and len(trimmed) > 4):
                headings.append(trimmed.lstrip("# ").strip())
        evidence["headings"] = headings[:10]

        if is_readme or "readme" in clean_text[:200].lower():
            evidence["readme_excerpt"] = clean_text[:1500]

    except Exception as exc:
        logger.error("Error extracting document evidence from %s: %s", file_path, exc)

    return evidence


def build_evidence(
    file_path: str,
    filename: Optional[str] = None,
    level: Optional[str] = None,
) -> Dict[str, Any]:
    """Build standardized evidence dictionary for a single file."""
    if not filename:
        filename = os.path.basename(file_path)

    ext = os.path.splitext(filename)[1].lower()

    if not level:
        if ext in TABULAR_EXTS:
            level = "A"
        elif ext in DOCUMENT_EXTS or "readme" in filename.lower():
            level = "B1"
        else:
            level = "A" if ext in {".csv", ".tsv"} else "B1"

    if level == "A":
        return _extract_tabular_evidence(file_path, filename)
    elif level == "B1":
        return _extract_document_evidence(file_path, filename)
    else:
        return {
            "file": filename,
            "level": level,
            "column_names": [],
            "leading_text": "",
            "readme_excerpt": None,
        }


def combine_multi_file_evidence(files_evidence: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Combine evidence from multiple proposal files, prioritizing README / data dictionary files first.

    Computes proposal-wide data_format, dataset_characteristics, temporal_coverage,
    geographic_coverage, sensitive column hints, and combined textual context.
    """
    if not files_evidence:
        return {}

    # Sort files: README / dictionary first
    def _file_sort_key(ev: Dict[str, Any]) -> int:
        fn = (ev.get("file") or "").lower()
        if "readme" in fn:
            return 0
        if "dictionary" in fn or "codebook" in fn:
            return 1
        return 2

    sorted_ev = sorted(files_evidence, key=_file_sort_key)

    filenames = [ev.get("file") for ev in sorted_ev if ev.get("file")]

    # 1. Plain-code Data Formats
    data_formats, data_formats_evidence = detect_data_formats(filenames)

    # 2. Plain-code Dataset Characteristics
    combined_columns: List[str] = []
    has_date = False
    has_num = False
    levels: Set[str] = set()

    for ev in sorted_ev:
        lvl = ev.get("level")
        if lvl:
            levels.add(lvl)
        for col in ev.get("column_names", []):
            if col not in combined_columns:
                combined_columns.append(col)
        if ev.get("has_date_col"):
            has_date = True
        if ev.get("has_numeric_col"):
            has_num = True

    primary_level = "A" if "A" in levels else ("B1" if "B1" in levels else "C")
    characteristics, characteristics_evidence = detect_dataset_characteristics(
        level=primary_level,
        filenames=filenames,
        column_names=combined_columns,
        has_date_col=has_date,
        has_numeric_col=has_num,
    )

    # 3. Plain-code Temporal Coverage (earliest/latest parsed from files)
    temporal_coverage = None
    temporal_coverage_evidence = None
    for ev in sorted_ev:
        if ev.get("temporal_coverage"):
            temporal_coverage = ev["temporal_coverage"]
            temporal_coverage_evidence = ev.get("temporal_coverage_evidence")
            break

    # 4. Plain-code Geographic Coverage
    geographic_coverage = None
    geographic_coverage_evidence = None
    for ev in sorted_ev:
        if ev.get("geographic_coverage"):
            geographic_coverage = ev["geographic_coverage"]
            geographic_coverage_evidence = ev.get("geographic_coverage_evidence")
            break

    # 5. Sensitive columns hint (personal columns)
    sensitive_cols: List[str] = []
    for ev in sorted_ev:
        for c in ev.get("sensitive_columns_detected", []):
            if c not in sensitive_cols:
                sensitive_cols.append(c)

    # 6. Combined README / Textual excerpts
    text_pieces = []
    for ev in sorted_ev:
        if ev.get("readme_excerpt"):
            text_pieces.append(f"[{ev.get('file')} README]:\n{ev.get('readme_excerpt')}")
        elif ev.get("leading_text") and len(text_pieces) < 2:
            text_pieces.append(f"[{ev.get('file')} Text]:\n{ev.get('leading_text')[:1000]}")

    combined_readme = "\n\n".join(text_pieces)[:3000] if text_pieces else None

    # Primary sample rows and sheet names from main file
    primary_ev = sorted_ev[0]
    sample_rows = primary_ev.get("sample_rows", [])
    sheet_names = []
    for ev in sorted_ev:
        for s in ev.get("sheet_names", []):
            if s not in sheet_names:
                sheet_names.append(s)

    return {
        "file": filenames[0] if filenames else "dataset",
        "filenames": filenames,
        "level": primary_level,
        "data_formats": data_formats,
        "data_formats_evidence": data_formats_evidence,
        "characteristics": characteristics,
        "characteristics_evidence": characteristics_evidence,
        "temporal_coverage": temporal_coverage,
        "temporal_coverage_evidence": temporal_coverage_evidence,
        "geographic_coverage": geographic_coverage,
        "geographic_coverage_evidence": geographic_coverage_evidence,
        "sensitive_columns_detected": sensitive_cols,
        "column_names": combined_columns[:50],
        "sheet_names": sheet_names,
        "sample_rows": sample_rows,
        "readme_excerpt": combined_readme,
        "files_detail": sorted_ev,
    }
