"""Passport scan discovery, OCR, MRZ parsing, and export-row preparation."""
from __future__ import annotations

import re
import subprocess
from difflib import SequenceMatcher
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageOps, ImageFilter

from core.helpers import get_app_base_path
from core.runtime_logging import log_event, log_exception

_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}


def cleanup_passport_folder(data_dir, traveler_id, keep_path=None,
                            keep_paths=None):
    """Delete prior supported passport scans for exactly one traveler."""
    safe_id = "".join(c for c in str(traveler_id or "")
                      if c.isalnum() or c in "-_")
    if not safe_id:
        raise ValueError("Invalid traveler id")
    documents_root = Path(data_dir).resolve() / "documents"
    passport_dir = (documents_root / safe_id / "passports").resolve()
    passport_dir.relative_to(documents_root.resolve())
    keep = {Path(path).resolve() for path in (keep_paths or [])}
    if keep_path:
        keep.add(Path(keep_path).resolve())
    deleted = 0
    errors = []
    for path in (passport_dir.rglob("*") if passport_dir.exists() else []):
        if not path.is_file() or path.suffix.lower() not in _EXTENSIONS:
            continue
        if path.resolve() in keep:
            continue
        try:
            path.unlink()
            deleted += 1
        except Exception as ex:
            errors.append((str(path), str(ex)))
    return deleted, errors


_MRZ_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ<"
_WEIGHT = (7, 3, 1)

_ISO3_CODES = {
    "AFG","ALB","DZA","ASM","AND","AGO","AIA","ATA","ATG","ARG","ARM","ABW",
    "AUS","AUT","AZE","BHS","BHR","BGD","BRB","BLR","BEL","BLZ","BEN","BMU",
    "BTN","BOL","BES","BIH","BWA","BVT","BRA","IOT","BRN","BGR","BFA","BDI",
    "CPV","KHM","CMR","CAN","CYM","CAF","TCD","CHL","CHN","CXR","CCK","COL",
    "COM","COG","COD","COK","CRI","CIV","HRV","CUB","CUW","CYP","CZE","DNK",
    "DJI","DMA","DOM","ECU","EGY","SLV","GNQ","ERI","EST","SWZ","ETH","FLK",
    "FRO","FJI","FIN","FRA","GUF","PYF","ATF","GAB","GMB","GEO","DEU","GHA",
    "GIB","GRC","GRL","GRD","GLP","GUM","GTM","GGY","GIN","GNB","GUY","HTI",
    "HMD","VAT","HND","HKG","HUN","ISL","IND","IDN","IRN","IRQ","IRL","IMN",
    "ISR","ITA","JAM","JPN","JEY","JOR","KAZ","KEN","KIR","PRK","KOR","KWT",
    "KGZ","LAO","LVA","LBN","LSO","LBR","LBY","LIE","LTU","LUX","MAC","MDG",
    "MWI","MYS","MDV","MLI","MLT","MHL","MTQ","MRT","MUS","MYT","MEX","FSM",
    "MDA","MCO","MNG","MNE","MSR","MAR","MOZ","MMR","NAM","NRU","NPL","NLD",
    "NCL","NZL","NIC","NER","NGA","NIU","NFK","MKD","MNP","NOR","OMN","PAK",
    "PLW","PSE","PAN","PNG","PRY","PER","PHL","PCN","POL","PRT","PRI","QAT",
    "REU","ROU","RUS","RWA","BLM","SHN","KNA","LCA","MAF","SPM","VCT","WSM",
    "SMR","STP","SAU","SEN","SRB","SYC","SLE","SGP","SXM","SVK","SVN","SLB",
    "SOM","ZAF","SGS","SSD","ESP","LKA","SDN","SUR","SJM","SWE","CHE","SYR",
    "TWN","TJK","TZA","THA","TLS","TGO","TKL","TON","TTO","TUN","TUR","TKM",
    "TCA","TUV","UGA","UKR","ARE","GBR","USA","UMI","URY","UZB","VUT","VEN",
    "VNM","VGB","VIR","WLF","ESH","YEM","ZMB","ZWE",
}

_MRZ_LINE_RE = re.compile(r"^[A-Z0-9<]{30,}$")

_KEYWORDS = [
    "EMIGRATION", "FATHER", "MOTHER", "ADDRESS", "PIN", "REPUBLIC",
    "INDIA", "SURNAME", "GIVEN", "DATE", "BIRTH", "PASSPORT",
    "NATIONALITY", "GUARDIAN", "SEX", "PLACE", "ISSUE", "EXPIRY"
]


def _clean(value):
    return str(value or "").strip()


def _folder_id(traveler_id):
    return _clean(traveler_id).replace("/", "_").replace("\\", "_")


def _fix_country(code: str) -> str:
    if not code:
        return ""
    table = str.maketrans({"0": "O", "1": "I", "5": "S", "8": "B",
                           "2": "Z", "6": "G", "4": "A"})
    return code.upper().replace("<", "").translate(table)[:3]


def _clean_name(segment: str) -> str:
    if not segment:
        return ""
    seg = re.sub(r"<{1,}", "<<", segment)
    seg = re.sub(r"([A-Z])\1{3,}", r"\1", seg)
    return seg.strip("<")


def discover_passport_files(traveler: dict, base_path=None) -> list[Path]:
    base = Path(base_path or get_app_base_path()).resolve()
    if base.name == "data":
        docs = (base / "documents").resolve()
        legacy_docs = (base.parent / "documents").resolve()
    else:
        docs = (base / "data" / "documents").resolve()
        legacy_docs = (base / "documents").resolve()
    found = []
    stored_values = {
        _clean(traveler.get("passport_scan")),
        _clean(traveler.get("passport_scan_path")),
    }
    for stored in stored_values - {""}:
        normalized = stored.replace("\\", "/")
        raw = Path(normalized)
        candidates = [raw] if raw.is_absolute() else [base / raw,
                                                       base.parent / raw]
        for candidate in candidates:
            candidate = candidate.resolve()
            if candidate.is_file() and candidate.suffix.lower() in _EXTENSIONS:
                found.append(candidate)
    tokens = {_folder_id(traveler.get("id"))}
    file_reference = _clean(traveler.get("file_reference"))
    if file_reference:
        tokens.add(_folder_id(file_reference))
    for token in {token for token in tokens if token}:
        for documents_root in (docs, legacy_docs):
            folder = documents_root / token / "passports"
            if folder.is_dir():
                found.extend(p for p in sorted(folder.rglob("*"))
                             if p.is_file() and p.suffix.lower() in _EXTENSIONS)
            for p in documents_root.glob(f"**/{token}/passports/*"):
                if p.is_file() and p.suffix.lower() in _EXTENSIONS:
                    found.append(p)
    unique, seen, seen_content = [], set(), set()
    for p in found:
        try:
            p = p.resolve()
            identity = (p.name.lower(), p.stat().st_size)
            if p not in seen and identity not in seen_content:
                unique.append(p); seen.add(p); seen_content.add(identity)
        except OSError:
            pass
    log_event("PASSPORT_READER", "DISCOVERY_RESULT",
              traveler_id=_clean(traveler.get("id")),
              base=str(base), documents=str(docs),
              legacy_documents=str(legacy_docs),
              file_count=len(unique),
              files=[str(path) for path in unique])
    return unique


def discover_files_in_folder(folder_path) -> list[Path]:
    folder = Path(_clean(folder_path)).expanduser()
    if not folder.is_dir():
        log_event("PASSPORT_READER", "LOCAL_FOLDER_MISSING",
                  folder=str(folder))
        return []
    found = []
    for p in sorted(folder.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in _EXTENSIONS:
            continue
        try:
            p.resolve().stat()
            found.append(p.resolve())
        except OSError:
            continue
    log_event("PASSPORT_READER", "LOCAL_FOLDER_DISCOVERY",
              folder=str(folder), file_count=len(found),
              files=[str(p) for p in found])
    return found


def _check_digit(text: str) -> str:
    total = 0
    for i, ch in enumerate(text):
        if ch not in _MRZ_CHARS:
            return "?"
        value = int(ch) if ch.isdigit() else (0 if ch == "<" else ord(ch) - 55)
        total += value * _WEIGHT[i % 3]
    return str(total % 10)


def _valid_field(value: str, digit: str) -> bool:
    return bool(value) and digit.isdigit() and _check_digit(value) == digit


def _date(value: str) -> str:
    if not re.fullmatch(r"\d{6}", value or ""):
        return ""
    yy, mm, dd = int(value[:2]), value[2:4], value[4:]
    year = 2000 + yy if yy <= (datetime.now().year % 100 + 20) else 1900 + yy
    try:
        return datetime(year, int(mm), int(dd)).strftime("%d-%m-%Y")
    except ValueError:
        return ""


def _normalize_line(line):
    line = re.sub(r"[^A-Za-z0-9<]", "", line.upper())
    return line.replace(" ", "")


def parse_mrz(text: str) -> dict:
    lines = [_normalize_line(x) for x in (text or "").splitlines()]
    lines = [x for x in lines if len(x) >= 30]
    candidates = []
    for i in range(len(lines) - 1):
        a, b = lines[i], lines[i + 1]
        if (a.startswith(("P<", "P0", "P1")) and len(a) >= 40
                and len(b) >= 40):
            candidates.append((a[:44].ljust(44, "<"), b[:44].ljust(44, "<")))
    if not candidates:
        return {"mrz_valid": False, "review_required": True,
                "review_reason": "MRZ not detected", "mrz_raw": ""}
    best = None
    for line1, line2 in reversed(candidates):
        raw_names = line1[5:44].split("<<", 1)
        surname = _clean_name(raw_names[0]).replace("<", " ").strip()
        given = _clean_name(raw_names[1] if len(raw_names) > 1 else "").replace("<", " ").strip()
        passport_no = line2[0:9].replace("<", "")
        passport_check = line2[9]
        nationality = _fix_country(line2[10:13])
        issuing_country = _fix_country(line1[2:5])
        dob, dob_check = line2[13:19], line2[19]
        sex = line2[20].replace("<", "X")
        expiry, expiry_check = line2[21:27], line2[27]
        personal, personal_check = line2[28:42], line2[42]
        checks = {
            "passport_no": _valid_field(passport_no, passport_check),
            "dob": _valid_field(dob, dob_check),
            "expiry": _valid_field(expiry, expiry_check),
            "composite": _valid_field(
                line2[:10] + line2[13:20] + line2[21:43], line2[43]),
            "nationality": nationality in _ISO3_CODES,
            "issuing_country": issuing_country in _ISO3_CODES,
            "names": bool(surname) and bool(given)
                     and not re.search(r"([A-Z])\1{3,}", surname + given),
        }
        valid = all(checks.values())
        parsed = {
            "document_code": line1[:2].replace("<", ""),
            "issuing_country": issuing_country,
            "surname": surname, "given_names": given,
            "passport_no": passport_no,
            "nationality": nationality,
            "date_of_birth": _date(dob),
            "sex": sex, "passport_expiry": _date(expiry),
            "personal_no": personal.replace("<", "").strip(),
            "mrz_valid": valid,
            "mrz_checks": "; ".join(k for k, v in checks.items() if v),
            "review_required": not valid,
            "review_reason": "" if valid else
                "MRZ check failed: "
                + ", ".join(k for k, v in checks.items() if not v),
            "mrz_raw": f"{line1}\n{line2}",
        }
        best = best or parsed
        if valid:
            return parsed
    return best


def _reconcile_mrz_name(parsed: dict, expected_name: str) -> tuple[dict, bool]:
    """Remove obvious OCR filler from a valid MRZ name when the traveler is known.

    MRZ check digits validate passport numbers and dates, not the spelling of
    the name. A scan can therefore pass MRZ checks while Tesseract adds tokens
    such as ``KK`` or ``KEE0``. Only reconcile when the OCR name is sufficiently
    similar to the stored traveler name; otherwise preserve the OCR value and
    require manual review.
    """
    expected_tokens = re.findall(r"[A-Z]+", str(expected_name or "").upper())
    parsed_tokens = re.findall(
        r"[A-Z]+", f"{parsed.get('surname', '')} {parsed.get('given_names', '')}".upper())
    if not expected_tokens or not parsed_tokens:
        return parsed, False
    expected_blob = " ".join(expected_tokens)
    parsed_blob = " ".join(parsed_tokens)
    similarity = SequenceMatcher(None, parsed_blob, expected_blob).ratio()
    suspicious = any(
        len(token) <= 2 or any(ch.isdigit() for ch in token)
        or len(set(token)) == 1 for token in parsed_tokens
    ) or similarity < 0.92
    if not suspicious or similarity < 0.72:
        return parsed, False

    # Preserve the MRZ surname/given-name boundary while replacing only the
    # spelling/noise within those token slots from the known traveler name.
    surname_count = len(re.findall(r"[A-Z]+", str(parsed.get('surname', '')).upper()))
    surname_count = max(1, min(surname_count, len(expected_tokens) - 1))
    corrected = dict(parsed)
    corrected["surname"] = " ".join(expected_tokens[:surname_count])
    corrected["given_names"] = " ".join(expected_tokens[surname_count:])
    corrected["review_required"] = True
    reason = "OCR name normalized against traveler record; verify Page 1"
    corrected["review_reason"] = reason
    log_event("PASSPORT_READER", "MRZ_NAME_NORMALIZED",
              expected_token_count=len(expected_tokens),
              parsed_token_count=len(parsed_tokens),
              similarity=round(similarity, 3), review_required=True)
    return corrected, True


def _traveler_name_in_passport_order(traveler: dict) -> str:
    """Return the form name in the passport/MRZ order: surname, given names.

    This application stores passport order in the Traveler form:
    ``first_name`` is the passport Surname and ``last_name`` is the passport
    Given Name(s). MRZ names also put the surname before the ``<<`` separator,
    so the stored form values are already in the required order.
    """
    surname = _clean(traveler.get("first_name"))
    given_names = _clean(traveler.get("last_name"))
    return " ".join(value for value in (surname, given_names) if value)


def _enhance_image(image):
    image = ImageOps.exif_transpose(image).convert("L")
    image = ImageOps.autocontrast(image)
    scale = max(1.0, 2000 / max(image.width, 1))
    if scale > 1.0:
        image = image.resize((int(image.width * scale), int(image.height * scale)),
                             Image.LANCZOS)
    return image.filter(ImageFilter.SHARPEN)


def _run_ocr(img, pytesseract):
    enhanced = _enhance_image(img)
    # Keep both sparse and block layouts. Passport biodata pages often have
    # two columns, while phone scans of the same page may look like a block.
    try:
        sparse_text = pytesseract.image_to_string(
            enhanced, lang="eng", config="--oem 3 --psm 11", timeout=90)
        block_text = pytesseract.image_to_string(
            enhanced, lang="eng", config="--oem 3 --psm 6", timeout=90)
    except Exception as ex:
        log_exception("PASSPORT_READER", "OCR_FULL_FAILED", ex)
        sparse_text = ""
        block_text = ""
    crop = enhanced.crop((0, int(enhanced.height * 0.60),
                          enhanced.width, enhanced.height))
    try:
        mrz_text = pytesseract.image_to_string(
            crop, lang="eng", timeout=90,
            config=("--oem 3 --psm 6 "
                    "-c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789<"),
        )
    except Exception as ex:
        log_exception("PASSPORT_READER", "OCR_MRZ_FAILED", ex)
        mrz_text = ""
    return (f"[PAGE OCR — SPARSE]\n{sparse_text}\n\n"
            f"[PAGE OCR — BLOCK]\n{block_text}\n\n"
            f"[MRZ OCR]\n{mrz_text}")


def _ocr_quality(text: str) -> int:
    """Score English passport labels and MRZ-shaped lines, not text length."""
    upper = str(text or "").upper()
    score = sum(8 for keyword in _KEYWORDS if keyword in upper)
    score += sum(20 for line in upper.splitlines()
                 if _MRZ_LINE_RE.fullmatch(re.sub(r"[^A-Z0-9<]", "", line))
                 and len(re.sub(r"[^A-Z0-9<]", "", line)) >= 40)
    score += min(len(re.findall(r"\b[A-Z]{3,}\b", upper)), 20)
    return score


def _ocr_page_image(image) -> str:
    try:
        import pytesseract
    except ImportError as ex:
        raise RuntimeError(
            "OCR engine unavailable: install pytesseract and tesseract") from ex

    # OSD frequently fails on sparse MRZ pages. Always evaluate all four
    # orientations and choose by passport-label/MRZ quality rather than the
    # first keyword found in a bad orientation.
    candidates = []
    for angle in (0, 90, 180, 270):
        rotated = image if angle == 0 else image.rotate(angle, expand=True)
        try:
            text = _run_ocr(rotated, pytesseract)
            candidates.append((_ocr_quality(text), len(text), angle, text))
            log_event("PASSPORT_READER", "OCR_ORIENTATION_RESULT",
                      angle=angle, quality=_ocr_quality(text), text_length=len(text))
        except Exception as ex:
            log_exception("PASSPORT_READER", "OCR_ORIENTATION_FAILED", ex,
                          angle=angle)
    if not candidates:
        return ""
    _, _, angle, text = max(candidates, key=lambda item: (item[0], item[1]))
    log_event("PASSPORT_READER", "OCR_ORIENTATION_SELECTED", angle=angle,
              quality=_ocr_quality(text))
    return text


def _ocr_image(path: Path) -> str:
    with Image.open(path) as image:
        return _ocr_page_image(image)


def _pdf_page_count(path: Path) -> int:
    try:
        result = subprocess.run(["pdfinfo", str(path)], capture_output=True,
                                text=True, timeout=20, check=False)
        match = re.search(r"^Pages:\s*(\d+)", result.stdout, re.MULTILINE)
        return max(1, int(match.group(1))) if match else 1
    except Exception:
        return 1


def _ocr_pdf_pages(path: Path) -> list[tuple[str, str]]:
    try:
        from pdf2image import convert_from_path
        import pytesseract
    except ImportError as ex:
        raise RuntimeError(
            "PDF OCR dependencies unavailable: install pdf2image, pytesseract, tesseract") from ex
    count = _pdf_page_count(path)
    chunks = []
    for page_number in range(1, count + 1):
        pages = convert_from_path(str(path), dpi=200,
                                  first_page=page_number,
                                  last_page=page_number, thread_count=1)
        if not pages:
            continue
        page = pages[0]
        try:
            chunks.append((f"page_{page_number}", _ocr_page_image(page)))
        finally:
            page.close()
            pages.clear()
            del pages
    return chunks


def _ocr_mixed_files(paths: list[Path]) -> list[tuple[str, str]]:
    chunks, page_index = [], 0
    for source in paths:
        try:
            if source.suffix.lower() == ".pdf":
                source_chunks = _ocr_pdf_pages(source)
            else:
                source_chunks = [("image_1", _ocr_image(source))]
            log_event("PASSPORT_READER", "OCR_SOURCE_COMPLETED",
                      source_type=source.suffix.lower().lstrip("."),
                      source_name=source.name[:120],
                      page_count=len(source_chunks))
        except Exception as ex:
            log_exception("PASSPORT_READER", "OCR_SOURCE_FAILED", ex,
                          source_type=source.suffix.lower().lstrip("."),
                          source_name=source.name[:120])
            continue
        for _, text in source_chunks:
            page_index += 1
            chunks.append((f"page_{page_index}", text))
            upper = str(text or "").upper()
            log_event("PASSPORT_READER", "OCR_PAGE_COMPLETED",
                      page=f"page_{page_index}",
                      characters=len(str(text or "")),
                      label_hits=sum(1 for keyword in _KEYWORDS
                                     if keyword in upper),
                      mrz_line_hits=sum(1 for line in str(text or "").splitlines()
                                        if _MRZ_LINE_RE.fullmatch(
                                            re.sub(r"[^A-Z0-9<]", "", line.upper()))))
    return chunks


def strip_mrz_text(text: str) -> str:
    if not text:
        return ""
    out, skipping = [], False
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("[MRZ OCR]"):
            skipping = True
            continue
        if skipping:
            if _MRZ_LINE_RE.match(s):
                continue
            skipping = False
        if _MRZ_LINE_RE.match(s):
            continue
        out.append(line)
    return "\n".join(out)


def read_passport(traveler: dict, path: Path, page_paths=None) -> dict:
    row = {
        "traveler_id": _clean(traveler.get("id")),
        "traveler_name": " ".join(
            x for x in [_clean(traveler.get("first_name")),
                        _clean(traveler.get("last_name"))] if x),
        "source_file": str(path), "source_files": str(path),
        "status": "ERROR", "review_required": True,
        "review_reason": "", "ocr_text": "", "mrz_valid": False,
        "pages_read": "",
        "front_status": "NOT READ", "back_status": "NOT READ",
        "front_page_ocr": "", "back_page_ocr": "",
        "page_1_status": "NOT READ", "last_page_status": "NOT READ",
        "page_1_ocr": "", "last_page_ocr": "", "page_2_ocr": "",
        "page_2_status": "NOT READ", "page_ocr": "",
    }
    try:
        sources = page_paths or [path]
        page_texts = _ocr_mixed_files(sources)
        row["source_files"] = "\n".join(str(source) for source in sources)
        text = "\n".join(text for _, text in page_texts)
        parsed = parse_mrz(text)
        # Compare/reconcile in passport order. This application stores
        # First Name = Surname and Last Name = Given Name(s), matching MRZ
        # order: Surname << Given Name(s).
        expected_passport_name = _traveler_name_in_passport_order(traveler)
        parsed, name_was_normalized = _reconcile_mrz_name(
            parsed, expected_passport_name)
        log_event("PASSPORT_READER", "TRAVELER_NAME_ORDER_RESOLVED",
                  traveler_id=row["traveler_id"],
                  form_first_name=_clean(traveler.get("first_name")),
                  form_last_name=_clean(traveler.get("last_name")),
                  expected_passport_name=expected_passport_name)
        row.update(parsed)
        log_event("PASSPORT_READER", "MRZ_REVIEW_DECISION",
                  traveler_id=row["traveler_id"], pages=len(page_texts),
                  mrz_valid=bool(parsed.get("mrz_valid")),
                  review_required=bool(parsed.get("review_required")),
                  review_reason=str(parsed.get("review_reason") or "")[:180])

        if str(row.get("nationality") or "") == "1ND":
            row["nationality"] = "IND"

        name_blob = f"{row.get('surname', '')} {row.get('given_names', '')}"
        if row.get("mrz_valid") and ("X" in name_blob or
                                      any(ch.isdigit() for ch in str(row.get("nationality")))):
            row["mrz_valid"] = False
            row["review_required"] = True
            row["review_reason"] = "OCR name or nationality uncertain; verify Page 1"

        row["ocr_text"] = text[:12000]
        row["pages_read"] = ", ".join(label for label, _ in page_texts)
        if page_texts:
            row["front_page_ocr"] = page_texts[0][1][:6000]
            row["front_status"] = "READ"
            row["page_1_ocr"] = row["front_page_ocr"]
            row["page_1_status"] = "READ"
            if len(page_texts) > 1:
                row["back_page_ocr"] = page_texts[1][1][:6000]
                row["back_status"] = "READ"
                row["page_2_ocr"] = row["back_page_ocr"]
                row["page_2_status"] = "READ"
                row["last_page_ocr"] = page_texts[-1][1][:6000]
                row["last_page_status"] = "READ"
            else:
                row["back_status"] = "NOT READ"
            row["page_ocr"] = "\n\n".join(
                f"--- {label.upper()} ---\n{text[:6000]}"
                for label, text in page_texts
            )
            log_event("PASSPORT_READER", "PAGE_ASSIGNMENT_COMPLETE",
                      traveler_id=row["traveler_id"], page_count=len(page_texts),
                      front_read=bool(row["front_page_ocr"]),
                      back_read=bool(row["back_page_ocr"]),
                      last_page_read=bool(row["last_page_ocr"]))
        row["status"] = (
            "REVIEW" if name_was_normalized or not parsed.get("mrz_valid")
            else "MRZ_OK")
        if name_was_normalized or not parsed.get("mrz_valid"):
            row["review_required"] = True
        return row
    except Exception as ex:
        row["review_reason"] = str(ex)
        log_exception("PASSPORT_READER", "read", ex,
                      traveler_id=row["traveler_id"], file=path.name)
        return row


def scan_travelers(travelers: list[dict], data_dir=None) -> list[dict]:
    rows, found_count, missing_count = [], 0, 0
    for traveler in travelers:
        files = discover_passport_files(traveler, data_dir)
        if not files:
            missing_count += 1
            log_event("PASSPORT_READER", "TRAVELER_SCAN_SKIPPED",
                      traveler_id=_clean(traveler.get("id")),
                      reason="no_passport_files")
            rows.append({
                "traveler_id": _clean(traveler.get("id")),
                "traveler_name": " ".join(
                    x for x in [_clean(traveler.get("first_name")),
                                _clean(traveler.get("last_name"))] if x),
                "source_file": "", "status": "NO SCAN",
                "review_required": True,
                "review_reason": "Passport PDF/JPEG not found",
                "mrz_valid": False,
            })
        else:
            found_count += 1
            rows.append(read_passport(traveler, files[0], files))
    log_event("PASSPORT_READER", "DISCOVERY_SUMMARY",
              traveler_count=len(travelers), found=found_count,
              missing=missing_count, data_dir=str(data_dir or ""))
    return rows


def read_folder(folder_path, file_paths=None) -> list[dict]:
    # If explicit file_paths are provided (e.g. from browser upload), use them directly
    if file_paths:
        sources = [Path(p).resolve() for p in file_paths if Path(p).is_file()]
        folder = Path("Uploaded_Files")
    else:
        folder = Path(_clean(folder_path)).expanduser()
        sources = discover_files_in_folder(folder)

    if not sources:
        return [{
            "traveler_id": "local:empty",
            "traveler_name": "Local: No Files Found",
            "source_file": str(folder), "source_files": "",
            "status": "NO SCAN", "review_required": True,
            "review_reason": "No PDF/JPEG/PNG files found or uploaded",
            "mrz_valid": False, "pages_read": "",
            "front_status": "NOT READ", "back_status": "NOT READ",
            "front_page_ocr": "", "back_page_ocr": "",
            "page_1_status": "NOT READ", "last_page_status": "NOT READ",
            "page_1_ocr": "", "last_page_ocr": "", "page_2_ocr": "",
            "page_ocr": "",
        }]

    synthetic = {
        "id": f"local:{folder.name}",
        "first_name": "Local",
        "last_name": folder.name,
    }
    
    # If multiple files are uploaded, process them as a single group
    row = read_passport(synthetic, sources[0], sources)
    row["traveler_id"] = synthetic["id"]
    row["traveler_name"] = f"Local: {folder.name}"
    return [row]
