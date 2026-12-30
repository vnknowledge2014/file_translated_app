"""XLSX (Excel) deterministic reconstruction.

Handles all Excel-specific concerns:
- Sheet name translation & sanitization (31-char limit, forbidden chars)
- Shared strings (xl/sharedStrings.xml) text replacement
- Worksheet inline strings and formula sheet-ref fixing
- Drawing/chart sheet-ref fixing
- Japanese font → Latin font patching
- Phonetic annotation (rPh/phoneticPr) stripping
- calcChain.xml removal for forced recalculation
- Stale cached <v> value stripping for JP formula cells
"""

import html
import copy
import logging
import math
import os
import posixpath
import re
import shutil
from typing import Any, Callable
import xml.etree.ElementTree as ET
import zipfile

from infitrans.config import settings
from infitrans.utils.safe_xml import safe_fromstring, safe_read_zip_member

from ..font_metrics import (
    JP_FONT_MAP,
    excel_max_digit_width_pt,
    measure_text_width_pt,
    resolve_jp_font,
)
from ._common import build_translation_map, replace_in_text
from ._ooxml import (
    NS,
    parse_dv_list_literal,
    patch_docprops_core_and_app,
    preserve_xml_declaration,
    read_xlsx_dv_spills,
    register_document_namespaces,
    replace_chart_string_values,
    replace_paragraph_runs,
    resolve_effective_target_lang,
    tokenize_excel_header_footer,
)
from .epub import _EMBEDDED_IMAGE_EXTS, _maybe_translate_embedded_image

logger = logging.getLogger(__name__)

# ── Constants ──

_FORBIDDEN_SHEET_CHARS = "\\/?*[]:\n\r\t|"

_JP_FONT_MAP = JP_FONT_MAP

_FONT_PATCH_FILES = {
    "xl/styles.xml",
    "xl/sharedStrings.xml",
}

_JP_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f]")
_NON_KATAKANA_CHOONPU_RE = re.compile(r"(?<![\u30a1-\u30fa])\u30fc(?![\u30a1-\u30fa])")
_LEADING_NAKAGURO_RE = re.compile(r"(^|\n)([\s\u3000]*)\u30fb[ \t\u3000]*")
_INLINE_NAKAGURO_RE = re.compile(r"[ \t]*\u30fb[ \t]*")
_CELL_REF_RE = re.compile(r"^([A-Z]+)(\d+)$")

_DANGLING_CONNECTORS = frozenset(
    {
        "theo",
        "của",
        "và",
        "cho",
        "với",
        "trên",
        "dưới",
        "trong",
        "ngoài",
        "để",
        "khi",
        "từ",
        "về",
        "đến",
        "bằng",
        "các",
        "những",
        "mỗi",
        "mọi",
        "sự",
        "việc",
        "for",
        "of",
        "by",
        "in",
        "on",
        "to",
        "with",
        "and",
        "or",
        "the",
        "a",
        "an",
    }
)

# Common first syllables of inseparable 2-syllable Vietnamese / Sino-Vietnamese compounds
_VI_COMPOUND_HEADS = frozenset(
    {
        "đăng",
        "lựa",
        "hạng",
        "hiển",
        "kiểm",
        "định",
        "quản",
        "xử",
        "phân",
        "thiết",
        "cập",
        "thông",
        "trạng",
        "dữ",
        "tài",
        "nhân",
        "bảo",
        "hệ",
        "cơ",
        "điều",
        "quy",
        "chi",
        "liên",
        "xác",
        "thực",
        "phê",
        "yêu",
        "đề",
        "biểu",
        "bắt",
        "kết",
        "tổng",
        "chuyển",
        "tham",
        "sử",
        "áp",
        "tự",
        "triển",
        "khởi",
        "cấu",
        "danh",
        "giao",
        "chức",
        "nghiệp",
        "thẩm",
        "đối",
        "nội",
        "ngoại",
        "tùy",
        "nguyên",
        "tiêu",
        "thuộc",
        "màn",
    }
)

_VI_COMPOUND_PAIRS = frozenset(
    {
        ("mục", "tiêu"),
        ("mục", "đích"),
        ("mục", "lục"),
        ("lịch", "sử"),
        ("báo", "cáo"),
        ("kế", "hoạch"),
        ("chứng", "từ"),
        ("hợp", "đồng"),
        ("hồ", "sơ"),
        ("ngân", "hàng"),
        ("truy", "cập"),
        ("hướng", "dẫn"),
        ("cài", "đặt"),
        ("đầu", "vào"),
        ("đầu", "ra"),
    }
)


# ── Punctuation & Sheet name helpers ──


def _is_cjk_lang(lang_code: str) -> bool:
    base = (lang_code or "").strip().lower().split("-")[0].split("_")[0]
    return base in {"ja", "jp", "zh", "ko"}


def _normalize_jp_punctuation(text: str, target_lang: str = "vi") -> str:
    """Normalize residual Japanese brackets, full-width spaces, and middle dots
    when reconstructing into a non-CJK target language."""
    if not text or _is_cjk_lang(target_lang):
        return text
    out = (
        text.replace("「", '"')
        .replace("」", '"')
        .replace("『", '"')
        .replace("』", '"')
    )
    out = re.sub(r"(^|\n)([\s\u3000]*)\u30fb(?=\s*$|\n)", r"\1\2•", out)
    out = _LEADING_NAKAGURO_RE.sub(r"\1\2• ", out)
    out = _INLINE_NAKAGURO_RE.sub(" / ", out)
    out = out.replace("\u3000", " ")
    out = _NON_KATAKANA_CHOONPU_RE.sub("-", out)
    return out


def _sanitize_sheet_name(name: str) -> str:
    """Strip forbidden Excel characters and truncate cleanly <= 31 chars without splitting compounds."""
    for c in _FORBIDDEN_SHEET_CHARS:
        name = name.replace(c, "_")
    name = re.sub(r"\s+", " ", name).strip("_ ")
    if not name:
        return ""
    if len(name) <= 31:
        return name
    truncated = name[:31]
    if name[31] not in (" ", "_"):
        cut = max(truncated.rfind(" "), truncated.rfind("_"))
        if cut >= 12:
            truncated = truncated[:cut]
    truncated = truncated.rstrip("_ ")

    # Step back across split 2-syllable Vietnamese compounds and dangling prepositions/articles,
    # while keeping standalone nouns (e.g. `_Đơn` in `_Đơn xin...`, `mục` in `theo mục lựa chọn`).
    while len(truncated) >= 12:
        rem = name[len(truncated) :].lstrip("_ ")
        last_sep = max(truncated.rfind(" "), truncated.rfind("_"))
        if last_sep < 10:
            break
        last_tok = truncated[last_sep + 1 :].strip().lower()
        next_tok = re.split(r"[\s_]+", rem, maxsplit=1)[0].strip().lower() if rem else ""
        rem_starts_cont = bool(rem) and rem[0].isalpha() and rem[0].islower()

        if last_tok in _DANGLING_CONNECTORS:
            truncated = truncated[:last_sep].rstrip("_ ")
            continue
        if rem_starts_cont and (
            last_tok in _VI_COMPOUND_HEADS
            or (last_tok, next_tok) in _VI_COMPOUND_PAIRS
        ):
            truncated = truncated[:last_sep].rstrip("_ ")
            continue
        break

    return truncated.rstrip("_ ")


def _assign_unique_sheet_names(
    all_names: list[str], tmap: dict[str, str]
) -> dict[str, str]:
    """Compute collision-free sanitized sheet names for all sheets in workbook order."""
    seen: set[str] = set()
    resolved: dict[str, str] = {}
    for name in all_names:
        if not name:
            seen.add("")
            continue
        if name == "_InfiTrans_DV" or re.match(r"^_InfiTrans_DV\d+$", name):
            seen.add(name.lower())
            resolved[name] = name
            continue
        trans = replace_in_text(name, tmap)
        final = _sanitize_sheet_name(trans if trans else name)
        if not final:
            final = name[:31]
        base, ctr = final, 1
        while final.lower() in seen:
            sfx = f"_{ctr}"
            trimmed = base[: 31 - len(sfx)].rstrip("_ ")
            final = (trimmed or base[: 31 - len(sfx)]) + sfx
            ctr += 1
        seen.add(final.lower())
        resolved[name] = final
    return resolved


def _build_sheet_name_map(file_path: str, tmap: dict[str, str]) -> dict[str, str]:
    """Pre-pass: read workbook.xml and build old→new sheet name map."""
    try:
        with zipfile.ZipFile(file_path, "r") as zp:
            if "xl/workbook.xml" not in zp.namelist():
                return {}
            wb_raw = zp.read("xl/workbook.xml").decode("utf-8")
            all_names = [
                html.unescape(n)
                for n in re.findall(r'<sheet\b[^>]+\bname="([^"]*)"', wb_raw)
            ]
            resolved = _assign_unique_sheet_names(all_names, tmap)
            return {old: new for old, new in resolved.items() if new != old}
    except Exception as e:
        logger.warning(f"Pre-pass sheet name map failed: {e}")
        return {}


# ── Sheet-ref replacement helpers ──


def _safe_replace(t: str, search: str, replacement: str) -> str:
    """Replace `search` in `t`, but skip occurrences preceded by ] (external refs)."""
    out: list[str] = []
    i = 0
    while i < len(t):
        idx = t.find(search, i)
        if idx == -1:
            out.append(t[i:])
            break
        if idx > 0 and t[idx - 1] == "]":
            out.append(t[i : idx + len(search)])
        else:
            out.append(t[i:idx])
            out.append(replacement)
        i = idx + len(search)
    return "".join(out)


def _needs_quoting(name: str) -> bool:
    """Check if a sheet name requires single-quote wrapping in Excel formulas.

    Excel requires quoting when the sheet name contains spaces, special
    characters, or Unicode (e.g., Vietnamese diacritics).
    """
    if " " in name:
        return True
    if any(c in name for c in r"![]''\"<>*+"):
        return True
    # Unicode characters (Vietnamese, CJK, etc.) also need quoting
    if any(ord(c) > 127 for c in name):
        return True
    return False


def _fix_sheet_refs_in_text(text: str, name_map: dict[str, str]) -> str:
    """Replace old sheet names in formula/defined-name text.

    Handles quoted ('Sheet'!) and unquoted (Sheet!) forms, including XML
    numeric/named character entities (e.g. &#9733;). Skips external refs ([N]Sheet!).
    """
    unesc = html.unescape(text)
    changed = unesc
    for old, new in sorted(name_map.items(), key=lambda x: -len(x[0])):
        changed = _safe_replace(changed, f"'{old}'!", f"'{new}'!")
        if " " not in old and not any(c in old for c in "![\\'"):
            if _needs_quoting(new):
                changed = _safe_replace(changed, f"{old}!", f"'{new}'!")
            else:
                changed = _safe_replace(changed, f"{old}!", f"{new}!")
    if changed == unesc:
        return text
    return html.escape(changed, quote=False)


def _fix_formula_sheet_refs(formula_text: str, sheet_name_map: dict[str, str]) -> str:
    """Replace old sheet names in worksheet formulas (handling XML entities)."""
    return _fix_sheet_refs_in_text(formula_text, sheet_name_map)


# ── Phonetic annotation stripping ──


def _strip_phonetic(si_element: ET.Element) -> None:
    """Remove all <rPh> and <phoneticPr> from an <si> element.

    Japanese XLSX files contain <rPh sb="X" eb="Y"> phonetic (furigana)
    annotations tied to character positions in the original text.
    After translation, these sb/eb indices point to invalid positions,
    causing Excel to flag the file as corrupted.
    """
    rph_tag = f"{{{NS['main']}}}rPh"
    ppr_tag = f"{{{NS['main']}}}phoneticPr"
    for child in list(si_element):
        if child.tag in (rph_tag, ppr_tag):
            si_element.remove(child)


def _strip_all_phonetics(root: ET.Element) -> None:
    """Strip ALL <rPh> and <phoneticPr> from every <si> in the tree.

    _strip_phonetic is called per-paragraph by replace_paragraph_runs,
    but only for entries that matched a translation. Entries that didn't
    match (unchanged JP text) still carry phoneticPr with indices that
    may become invalid after other entries are modified, causing Excel
    to flag the file as corrupted.
    """
    si_tag = f"{{{NS['main']}}}si"
    for si in root.iter(si_tag):
        _strip_phonetic(si)


# ── Font patching ──


_FONT_VAL_TAG_RE = re.compile(r"<(?:[\w.-]+:)?(?:name|rFont)\b[^>]*>")
_FONT_TF_TAG_RE = re.compile(r"<(?:[\w.-]+:)?(?:latin|ea|cs|font)\b[^>]*>")
_FONT_RFONTS_TAG_RE = re.compile(r"<(?:[\w.-]+:)?rFonts\b[^>]*>")
_VAL_ATTR_RE = re.compile(r"""(\bval\s*=\s*)(["'])([^"']+)(\2)""")
_TF_ATTR_RE = re.compile(r"""(\btypeface\s*=\s*)(["'])([^"']+)(\2)""")
_RFONTS_ATTR_RE = re.compile(
    r"""(\b(?:[\w.-]+:)?(?:ascii|hAnsi|eastAsia|cs)\s*=\s*)(["'])([^"']+)(\2)"""
)


def _replace_font_attr_match(m: re.Match) -> str:
    raw_name = html.unescape(m.group(3))
    mapped = resolve_jp_font(raw_name)
    if mapped and mapped != raw_name:
        quote = m.group(2)
        return f"{m.group(1)}{quote}{html.escape(mapped, quote=True)}{quote}"
    return m.group(0)


def _patch_japanese_fonts(buffer: bytes, filename: str) -> bytes:
    """Replace Japanese fonts with Latin equivalents in SpreadsheetML and DrawingML XML."""
    try:
        s = buffer.decode("utf-8")
        new_s = _FONT_VAL_TAG_RE.sub(
            lambda tm: _VAL_ATTR_RE.sub(_replace_font_attr_match, tm.group(0)), s
        )
        new_s = _FONT_TF_TAG_RE.sub(
            lambda tm: _TF_ATTR_RE.sub(_replace_font_attr_match, tm.group(0)), new_s
        )
        if "rFonts" in new_s:
            new_s = _FONT_RFONTS_TAG_RE.sub(
                lambda tm: _RFONTS_ATTR_RE.sub(_replace_font_attr_match, tm.group(0)),
                new_s,
            )
        if new_s != s:
            logger.debug(f"Replaced Japanese fonts in {filename}")
            return new_s.encode("utf-8")
        return buffer
    except Exception as e:
        logger.error(f"Error patching fonts in {filename}: {e}")
        return buffer


# ── Workbook.xml processing ──


def _patch_workbook_xml(
    buffer: bytes,
    tmap: dict[str, str],
    sheet_name_map: dict[str, str],
) -> tuple[bytes, int]:
    """Process xl/workbook.xml: translate sheet names, fix definedNames, inject calcPr.

    Uses regex byte surgery instead of ET to avoid namespace prefix corruption.

    Returns:
        Tuple of (modified buffer, replacement count).
    """
    replaced = 0
    try:
        raw_str = buffer.decode("utf-8")

        all_names = [
            html.unescape(n)
            for n in re.findall(r'<sheet\b[^>]+\bname="([^"]*)"', raw_str)
        ]
        name_map = _assign_unique_sheet_names(all_names, tmap)

        # Replace sheet name attributes
        def _replace_sheet_name(m):
            nonlocal replaced
            raw_old = m.group(1)
            old = html.unescape(raw_old)
            new = name_map.get(old, old)
            if new != old and replace_in_text(old, tmap):
                replaced += 1
            return m.group(0).replace(
                f'name="{raw_old}"', f'name="{html.escape(new)}"', 1
            )

        new_str = re.sub(
            r'<sheet\b[^>]+\bname="([^"]*)"[^>]*/?>',
            _replace_sheet_name,
            raw_str,
        )

        # Fix <definedName> formula refs
        if name_map:
            new_str = re.sub(
                r"<definedName([^>]*)>([^<]*)</definedName>",
                lambda m: (
                    f"<definedName{m.group(1)}>"
                    f"{_fix_sheet_refs_in_text(m.group(2), name_map)}"
                    f"</definedName>"
                ),
                new_str,
            )

        # Inject fullCalcOnLoad to force Excel recalculation (only if not already present)
        if "<calcPr " in new_str and "fullCalcOnLoad" not in new_str:
            new_str = re.sub(r"<calcPr\s", '<calcPr fullCalcOnLoad="1" ', new_str)

        if new_str != raw_str:
            buffer = new_str.encode("utf-8")

    except Exception as e:
        logger.error(f"Error processing workbook.xml: {e}")

    return buffer, replaced


# ── Worksheet processing ──


def _process_worksheet(
    buffer: bytes,
    sheet_name_map: dict[str, str],
) -> bytes:
    """Process a worksheet XML: fix formula sheet refs and strip stale cached values."""
    # Fix formula sheet references (including x14 <xm:f>)
    if sheet_name_map:
        buf_str = buffer.decode("utf-8")
        new_buf = re.sub(
            r"<(f|formula|formula1|formula2|formula3|xm:f)([^>]*)>([^<]*)</\1>",
            lambda m: (
                f"<{m.group(1)}{m.group(2)}>"
                f"{_fix_formula_sheet_refs(m.group(3), sheet_name_map)}"
                f"</{m.group(1)}>"
            ),
            buf_str,
        )
        if new_buf != buf_str:
            buffer = new_buf.encode("utf-8")

    # Strip stale cached <v> values from formula cells with Japanese text
    buf_str_v = buffer.decode("utf-8")

    def _strip_jp_cached(m):
        cached_val = m.group(2)
        if _JP_CHAR_RE.search(cached_val):
            return m.group(1)  # drop <v>...</v>
        return m.group(0)

    cleaned = re.sub(r"(</f>)(<v>[^<]*</v>)", _strip_jp_cached, buf_str_v)
    if cleaned != buf_str_v:
        buffer = cleaned.encode("utf-8")

    return buffer


# ── Custom <numFmt>, <headerFooter>, and <dataValidation> Spill ──

_NUMFMT_UNITS_VI: dict[str, str] = {
    "年度": " năm TC",
    "年": " năm",
    "ヶ月": " tháng",
    "ヵ月": " tháng",
    "カ月": " tháng",
    "か月": " tháng",
    "ケ月": " tháng",
    "月": " tháng",
    "週間": " tuần",
    "週": " tuần",
    "営業日": " ngày làm việc",
    "稼働日": " ngày làm việc",
    "日間": " ngày",
    "日": " ngày",
    "時間": " giờ",
    "分": " phút",
    "秒": " giây",
    "歳": " tuổi",
    "才": " tuổi",
    "人月": " người-tháng",
    "人日": " người-ngày",
    "人時": " người-giờ",
    "人": " người",
    "名": " người",
    "件": " mục",
    "回": " lần",
    "個": " cái",
    "本": " cái",
    "枚": " tờ",
    "台": " máy",
    "冊": " cuốn",
    "部": " bản",
    "式": " bộ",
    "点": " điểm",
    "箇所": " vị trí",
    "画面": " màn hình",
    "帳票": " biểu mẫu",
    "項目": " hạng mục",
    "桁": " chữ số",
    "文字": " ký tự",
    "バイト": " byte",
    "章": " chương",
    "節": " mục",
    "番": " số",
    "号": " số",
    "度": " độ",
    "割": " phần",
    "兆円": " nghìn tỷ JPY",
    "億円": " trăm triệu JPY",
    "百万円": " triệu JPY",
    "万円": " vạn JPY",
    "千円": " nghìn JPY",
    "円": " JPY",
    "税込": " (đã gồm thuế)",
    "税抜": " (chưa thuế)",
    "社": " công ty",
    "行": " dòng",
    "列": " cột",
    "頁": " trang",
    "ページ": " trang",
    "倍": "x",
    "約": "~",
}

_NUMFMT_UNITS_EN: dict[str, str] = {
    "年度": " FY",
    "年": " yrs",
    "ヶ月": " mos",
    "ヵ月": " mos",
    "カ月": " mos",
    "か月": " mos",
    "ケ月": " mos",
    "月": " mo",
    "週間": " wks",
    "週": " wks",
    "営業日": " bus. days",
    "稼働日": " workdays",
    "日間": " days",
    "日": " days",
    "時間": " hrs",
    "分": " mins",
    "秒": " secs",
    "歳": " yrs",
    "才": " yrs",
    "人月": " man-mo",
    "人日": " man-days",
    "人時": " man-hrs",
    "人": " ppl",
    "名": " ppl",
    "件": " items",
    "回": " times",
    "個": " pcs",
    "本": " pcs",
    "枚": " sheets",
    "台": " units",
    "冊": " vols",
    "部": " copies",
    "式": " set",
    "点": " pts",
    "箇所": " places",
    "画面": " screens",
    "帳票": " forms",
    "項目": " fields",
    "桁": " digits",
    "文字": " chars",
    "バイト": " bytes",
    "章": " ch",
    "節": " sec",
    "番": " no.",
    "号": " no.",
    "度": " deg",
    "割": " tenths",
    "兆円": " T JPY",
    "億円": " 100M JPY",
    "百万円": " M JPY",
    "万円": " 10k JPY",
    "千円": " kJPY",
    "円": " JPY",
    "税込": " (tax incl.)",
    "税抜": " (tax excl.)",
    "社": " cos",
    "行": " rows",
    "列": " cols",
    "頁": " pp",
    "ページ": " pp",
    "倍": "x",
    "約": "~",
}


_ERA_YEAR_PAT = (
    r'(?:\[\$-[^\]]*\]\s*)?(?<![A-Za-z0#])'
    r'(?:(?:g{1,3}(?:[\s./\-]|"[^"]*")*)?(?:yyyy|yy|e{1,2})"年"|g{1,3}"元年")'
)
_ERA_FY_PAT = (
    r'(?:\[\$-[^\]]*\]\s*)?(?<![A-Za-z0#])'
    r'(?:(?:g{1,3}(?:[\s./\-]|"[^"]*")*)?(?:yyyy|yy|e{1,2})"年度"|g{1,3}"元年度")'
)
_JP_DAY_AND_WEEKDAY_PAT = (
    r'd{1,2}(?:'
    r'"日[\(（]"[aA]{3,4}"[\)）]"'
    r'|"日"\s*(?:"[\(（]"[aA]{3,4}"[\)）]"|\\\([aA]{3,4}\\\)|[\(（][aA]{3,4}[\)）]|[aA]{3,4})?'
    r")"
)


def extract_custom_numfmt_literals(fmt: str) -> list[str]:
    """Return custom non-ASCII quoted text literals from `<numFmt formatCode>` not covered by static date/unit rules."""
    if not fmt or '"' not in fmt:
        return []
    stripped = re.sub(rf"{_ERA_FY_PAT}", "", fmt, flags=re.IGNORECASE)
    stripped = re.sub(
        rf'{_ERA_YEAR_PAT}\s*m{{1,2}}"月"\s*{_JP_DAY_AND_WEEKDAY_PAT}',
        "",
        stripped,
        flags=re.IGNORECASE,
    )
    stripped = re.sub(
        rf'{_ERA_YEAR_PAT}\s*m{{1,2}}"月"',
        "",
        stripped,
        flags=re.IGNORECASE,
    )
    stripped = re.sub(rf"{_ERA_YEAR_PAT}", "", stripped, flags=re.IGNORECASE)
    stripped = re.sub(
        rf'(?:\[\$-[^\]]*\]\s*)?m{{1,2}}"月"\s*{_JP_DAY_AND_WEEKDAY_PAT}',
        "",
        stripped,
        flags=re.IGNORECASE,
    )
    stripped = re.sub(
        r'(?:\[\$-[^\]]*\]\s*)?h{1,2}"時"\s*m{1,2}"分"\s*s{1,2}"秒"',
        "",
        stripped,
        flags=re.IGNORECASE,
    )
    stripped = re.sub(
        r'(?:\[\$-[^\]]*\]\s*)?h{1,2}"時"\s*m{1,2}"分"',
        "",
        stripped,
        flags=re.IGNORECASE,
    )
    out: list[str] = []
    for m in re.finditer(r'"([^"]*)"', stripped):
        clean = m.group(1).strip()
        if (
            clean
            and clean not in _NUMFMT_UNITS_EN
            and any(ord(ch) >= 0x80 and ch.isalpha() for ch in clean)
        ):
            out.append(clean)
    return out


def _localize_numfmt_code(
    fmt: str,
    eff_target_lang: str,
    tmap: dict[str, str] | None = None,
) -> str:
    """Deterministically localize Japanese/custom Excel <numFmt formatCode> strings."""
    has_jp = bool(fmt and _JP_CHAR_RE.search(fmt))
    has_non_ascii_quote = bool(
        fmt and tmap and '"' in fmt and any(ord(ch) >= 0x80 for ch in fmt)
    )
    if not fmt or _is_cjk_lang(eff_target_lang) or not (has_jp or has_non_ascii_quote):
        return fmt

    out = fmt
    if has_jp:
        # Fiscal-year era/year date patterns (e.g. ggge"年度", yyyy"年度") -> yyyy"年度" (then unit-localized)
        out = re.sub(
            rf"{_ERA_FY_PAT}",
            'yyyy"年度"',
            out,
            flags=re.IGNORECASE,
        )
        # Era & Gregorian Japanese date patterns -> ISO-style format codes
        out = re.sub(
            rf'{_ERA_YEAR_PAT}\s*m{{1,2}}"月"\s*{_JP_DAY_AND_WEEKDAY_PAT}',
            r"yyyy\\-mm\\-dd",
            out,
            flags=re.IGNORECASE,
        )
        out = re.sub(
            rf'{_ERA_YEAR_PAT}\s*m{{1,2}}"月"',
            r"yyyy\\-mm",
            out,
            flags=re.IGNORECASE,
        )
        out = re.sub(
            rf"{_ERA_YEAR_PAT}",
            "yyyy",
            out,
            flags=re.IGNORECASE,
        )
        out = re.sub(
            rf'(?:\[\$-[^\]]*\]\s*)?m{{1,2}}"月"\s*{_JP_DAY_AND_WEEKDAY_PAT}',
            r"mm\\-dd",
            out,
            flags=re.IGNORECASE,
        )
        out = re.sub(
            r'(?:\[\$-[^\]]*\]\s*)?h{1,2}"時"\s*m{1,2}"分"\s*s{1,2}"秒"',
            "h:mm:ss",
            out,
            flags=re.IGNORECASE,
        )
        out = re.sub(
            r'(?:\[\$-[^\]]*\]\s*)?h{1,2}"時"\s*m{1,2}"分"',
            "h:mm",
            out,
            flags=re.IGNORECASE,
        )

    units = _NUMFMT_UNITS_VI if eff_target_lang == "vi" else _NUMFMT_UNITS_EN

    def _replace_quoted_unit(m: re.Match) -> str:
        inner = m.group(1)
        if not any(ord(ch) >= 0x80 for ch in inner):
            return m.group(0)
        clean = inner.strip()
        if clean in units:
            return f'"{units[clean]}"'
        if tmap:
            trans = replace_in_text(clean, tmap)
            if trans:
                safe_t = trans.replace('"', "")
                lead_sp = (
                    " "
                    if inner.startswith(" ") and not safe_t.startswith(" ")
                    else ""
                )
                trail_sp = (
                    " " if inner.endswith(" ") and not safe_t.endswith(" ") else ""
                )
                if (
                    not lead_sp
                    and not trail_sp
                    and m.start() > 0
                    and out[m.start() - 1] in "0#?)"
                ):
                    lead_sp = " "
                return f'"{lead_sp}{safe_t}{trail_sp}"'
        return m.group(0)

    out = re.sub(r'"([^"]*)"', _replace_quoted_unit, out)
    return out


def _patch_styles_numfmts(
    buffer: bytes,
    eff_target_lang: str,
    tmap: dict[str, str] | None = None,
) -> bytes:
    """Localize Japanese custom <numFmt formatCode='...'> entries inside xl/styles.xml."""
    if _is_cjk_lang(eff_target_lang) or b"numFmt" not in buffer:
        return buffer
    try:
        raw_str = buffer.decode("utf-8")

        def _patch_tag(m: re.Match) -> str:
            tag = m.group(0)
            fc_m = re.search(r'\bformatCode="([^"]*)"', tag)
            if not fc_m:
                return tag
            raw_fc = fc_m.group(1)
            unesc = html.unescape(raw_fc)
            localized = _localize_numfmt_code(unesc, eff_target_lang, tmap=tmap)
            if localized == unesc:
                return tag
            esc = html.escape(localized, quote=True)
            return tag[: fc_m.start(1)] + esc + tag[fc_m.end(1) :]

        new_str = re.sub(r"<numFmt\b[^>]*/?>", _patch_tag, raw_str)
        if new_str != raw_str:
            return new_str.encode("utf-8")
    except Exception as exc:
        logger.debug("Skipping numFmt localization: %s", exc)
    return buffer


_XLSX_DV_ATTR_LIMITS: dict[str, int] = {
    "promptTitle": 32,
    "errorTitle": 32,
    "prompt": 255,
    "error": 255,
}
_XLSX_HF_TAGS = (
    "oddHeader",
    "oddFooter",
    "evenHeader",
    "evenFooter",
    "firstHeader",
    "firstFooter",
)
_X14_NS = "http://schemas.microsoft.com/office/spreadsheetml/2009/9/main"
_XM_NS = "http://schemas.microsoft.com/office/excel/2006/main"


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _rebuild_excel_header_footer(
    raw_text: str,
    tmap: dict[str, str],
    eff_target_lang: str,
) -> tuple[str, int]:
    """Translate text tokens in an Excel <headerFooter> string while preserving control codes."""
    tokens = tokenize_excel_header_footer(raw_text)
    if not tokens:
        return raw_text, 0

    changed = 0
    rebuilt_parts: list[tuple[bool, str]] = []
    prev_ctrl = ""

    for is_ctrl, tok in tokens:
        if is_ctrl:
            rebuilt_parts.append((True, tok))
            prev_ctrl = tok
            continue

        core = tok.strip()
        if not core:
            rebuilt_parts.append((False, tok.replace("&", "&&")))
            prev_ctrl = ""
            continue

        lead_len = len(tok) - len(tok.lstrip())
        trail_len = len(tok) - len(tok.rstrip())
        lead_ws = tok[:lead_len]
        trail_ws = tok[len(tok) - trail_len :] if trail_len > 0 else ""

        trans = replace_in_text(core, tmap) if tmap else None
        if trans is None and not _is_cjk_lang(eff_target_lang):
            norm = _normalize_jp_punctuation(core, eff_target_lang)
            if norm != core:
                trans = norm

        if trans is not None and trans != core:
            changed += 1
            is_field_ctrl = prev_ctrl in (
                "&D",
                "&T",
                "&P",
                "&N",
                "&F",
                "&A",
                "&Z",
            ) or (
                prev_ctrl.startswith(("&[", "&P+", "&P-", "&N+", "&N-"))
                and prev_ctrl.lower() != "&[picture]"
            )
            if (
                not lead_ws
                and is_field_ctrl
                and trans
                and trans[0].isalnum()
                and ord(trans[0]) < 0x3000
            ):
                lead_ws = " "
            elif (
                not lead_ws
                and re.match(r"^&\d{1,3}$", prev_ctrl)
                and trans
                and trans[0].isdigit()
            ):
                lead_ws = " "
            escaped_txt = (lead_ws + trans + trail_ws).replace("&", "&&")
            rebuilt_parts.append((False, escaped_txt))
        else:
            rebuilt_parts.append((False, tok.replace("&", "&&")))
        prev_ctrl = ""

    if changed == 0:
        return raw_text, 0

    joined = "".join(p for _, p in rebuilt_parts)
    # Enforce Excel's 255 UTF-16 code unit limit on header/footer strings without breaking control codes
    while _utf16_units(joined) > 255:
        longest_idx = -1
        longest_len = 0
        for idx, (is_ctrl, p) in enumerate(rebuilt_parts):
            if not is_ctrl and len(p) > longest_len:
                longest_len = len(p)
                longest_idx = idx
        if longest_idx < 0 or longest_len <= 2:
            break
        excess = max(2, _utf16_units(joined) - 254)
        cur_p = rebuilt_parts[longest_idx][1]
        trimmed = cur_p[: max(1, len(cur_p) - excess)].rstrip("&") + "…"
        rebuilt_parts[longest_idx] = (False, trimmed)
        joined = "".join(p for _, p in rebuilt_parts)

    return joined, changed


def _translate_dv_items(
    items: list[str],
    tmap: dict[str, str],
    eff_target_lang: str,
) -> tuple[list[str], bool]:
    new_items: list[str] = []
    any_changed = False
    for raw_item in items:
        clean = raw_item.strip()
        trans = replace_in_text(clean, tmap) if (clean and tmap) else None
        if trans is not None:
            cand = trans
        elif not _is_cjk_lang(eff_target_lang):
            cand = _normalize_jp_punctuation(raw_item, eff_target_lang)
        else:
            cand = raw_item
        if cand != raw_item:
            any_changed = True
        new_items.append(cand)
    return new_items, any_changed


def _register_dv_spill(
    dv_spill_entries: list[tuple[str, list[str]]],
    items: list[str],
) -> str:
    for dn_name, existing in dv_spill_entries:
        if existing == items:
            return dn_name
    max_num = max(
        (
            int(m.group(1))
            for dn_name, _ in dv_spill_entries
            if (m := re.match(r"^_InfiTrans_DV_(\d+)$", dn_name))
        ),
        default=0,
    )
    new_dn = f"_InfiTrans_DV_{max_num + 1}"
    dv_spill_entries.append((new_dn, list(items)))
    return new_dn


def _process_worksheet_dvs_and_hf(
    buffer: bytes,
    fn: str,
    tmap: dict[str, str],
    eff_target_lang: str,
    dv_spill_entries: list[tuple[str, list[str]]],
) -> tuple[bytes, int]:
    """Translate <dataValidation>, <x14:dataValidation>, and <headerFooter> inside a worksheet."""
    if b"dataValidation" not in buffer and b"headerFooter" not in buffer:
        return buffer, 0

    changed = 0
    m_ns = f"{{{NS['main']}}}"
    try:
        register_document_namespaces(buffer)
        root = safe_fromstring(buffer, fn)

        for dv in root.iter(f"{m_ns}dataValidation"):
            for attr, max_len in _XLSX_DV_ATTR_LIMITS.items():
                aval = (dv.get(attr) or "").strip()
                if aval and tmap:
                    trans = replace_in_text(aval, tmap)
                    if trans and trans != aval:
                        dv.set(
                            attr,
                            trans[: max_len - 1] + "…"
                            if len(trans) > max_len
                            else trans,
                        )
                        changed += 1
            if (dv.get("type") or "") == "list":
                f1 = dv.find(f"{m_ns}formula1")
                raw_f1 = (f1.text or "").strip() if f1 is not None else ""
                items = parse_dv_list_literal(raw_f1)
                if items and f1 is not None:
                    new_items, items_changed = _translate_dv_items(
                        items, tmap, eff_target_lang
                    )
                    already_oversized = (
                        len(raw_f1) >= 2
                        and _utf16_units(raw_f1[1:-1].replace('""', '"')) > 255
                    )
                    if items_changed or already_oversized:
                        has_forbidden = any(
                            any(ch in it for ch in (',', '"', "\n", "\r"))
                            for it in new_items
                        )
                        inline_lit = '"' + ",".join(new_items) + '"'
                        if not has_forbidden and _utf16_units(inline_lit) <= 250:
                            f1.text = inline_lit
                        else:
                            f1.text = _register_dv_spill(dv_spill_entries, new_items)
                        changed += 1

        for dv in root.iter(f"{{{_X14_NS}}}dataValidation"):
            for attr, max_len in _XLSX_DV_ATTR_LIMITS.items():
                aval = (dv.get(attr) or "").strip()
                if aval and tmap:
                    trans = replace_in_text(aval, tmap)
                    if trans and trans != aval:
                        dv.set(
                            attr,
                            trans[: max_len - 1] + "…"
                            if len(trans) > max_len
                            else trans,
                        )
                        changed += 1
                ch_el = dv.find(f"{{{_X14_NS}}}{attr}")
                if ch_el is not None and tmap:
                    xm_f = ch_el.find(f"{{{_XM_NS}}}f")
                    if xm_f is not None:
                        raw_v = (xm_f.text or "").strip()
                        if len(raw_v) >= 2 and raw_v.startswith('"') and raw_v.endswith('"'):
                            lit_v = raw_v[1:-1].replace('""', '"').strip()
                            trans = replace_in_text(lit_v, tmap) if lit_v else None
                            if trans and trans != lit_v:
                                capped = (
                                    trans[: max_len - 1] + "…"
                                    if len(trans) > max_len
                                    else trans
                                )
                                xm_f.text = '"' + capped.replace('"', '""') + '"'
                                changed += 1
                    elif (ch_el.text or "").strip():
                        lit_v = (ch_el.text or "").strip()
                        trans = replace_in_text(lit_v, tmap)
                        if trans and trans != lit_v:
                            ch_el.text = (
                                trans[: max_len - 1] + "…"
                                if len(trans) > max_len
                                else trans
                            )
                            changed += 1
            if (dv.get("type") or "") == "list":
                f1_container = dv.find(f"{{{_X14_NS}}}formula1")
                target_el = (
                    f1_container.find(f"{{{_XM_NS}}}f")
                    if f1_container is not None
                    else None
                )
                if target_el is None:
                    target_el = f1_container
                raw_f1 = (target_el.text or "").strip() if target_el is not None else ""
                items = parse_dv_list_literal(raw_f1)
                if items and target_el is not None:
                    new_items, items_changed = _translate_dv_items(
                        items, tmap, eff_target_lang
                    )
                    already_oversized = (
                        len(raw_f1) >= 2
                        and _utf16_units(raw_f1[1:-1].replace('""', '"')) > 255
                    )
                    if items_changed or already_oversized:
                        has_forbidden = any(
                            any(ch in it for ch in (',', '"', "\n", "\r"))
                            for it in new_items
                        )
                        inline_lit = '"' + ",".join(new_items) + '"'
                        if not has_forbidden and _utf16_units(inline_lit) <= 250:
                            target_el.text = inline_lit
                        else:
                            target_el.text = _register_dv_spill(
                                dv_spill_entries, new_items
                            )
                        changed += 1

        for hf in root.iter(f"{m_ns}headerFooter"):
            for child_name in _XLSX_HF_TAGS:
                child = hf.find(f"{m_ns}{child_name}")
                if child is not None and child.text:
                    new_hf, hf_cnt = _rebuild_excel_header_footer(
                        child.text, tmap, eff_target_lang
                    )
                    if hf_cnt > 0 and new_hf != child.text:
                        child.text = new_hf
                        changed += hf_cnt

        if changed > 0:
            return preserve_xml_declaration(root, buffer), changed
    except Exception as exc:
        logger.warning("Worksheet DV/headerFooter processing failed for %s: %s", fn, exc)
    finally:
        ET.register_namespace("", NS["main"])

    return buffer, 0


def _idx_to_col_letters(col_1based: int) -> str:
    chars: list[str] = []
    n = col_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _inject_dv_spill_sheet(
    entries: list[tuple[zipfile.ZipInfo, bytes]],
    dv_spill_entries: list[tuple[str, list[str]]],
) -> list[tuple[zipfile.ZipInfo, bytes]]:
    """Inject or update a single `veryHidden` worksheet `_InfiTrans_DV` for oversized dropdown lists."""
    if not dv_spill_entries:
        return entries

    import posixpath

    by_name = {info.filename: buf for info, buf in entries}
    if (
        "xl/workbook.xml" not in by_name
        or "xl/_rels/workbook.xml.rels" not in by_name
        or "[Content_Types].xml" not in by_name
    ):
        return entries

    wb_str = by_name["xl/workbook.xml"].decode("utf-8")
    rels_str = by_name["xl/_rels/workbook.xml.rels"].decode("utf-8")
    ct_str = by_name["[Content_Types].xml"].decode("utf-8")

    spill_name = "_InfiTrans_DV"
    existing_sheet_m = re.search(
        r'<sheet\b[^>]*\bname="_InfiTrans_DV"[^>]*/?>', wb_str
    )
    reusing_existing = False
    zip_sheet_path = ""
    rel_target = ""
    new_rid = ""

    if existing_sheet_m:
        sh_tag = existing_sheet_m.group(0)
        rid_m = re.search(r'\b(?:[\w.-]+:)?id="([^"]+)"', sh_tag)
        if rid_m:
            existing_rid = rid_m.group(1)
            rel_m = re.search(
                rf'<Relationship\b[^>]*\bId="{re.escape(existing_rid)}"[^>]*\bTarget="([^"]+)"',
                rels_str,
            ) or re.search(
                rf'<Relationship\b[^>]*\bTarget="([^"]+)"[^>]*\bId="{re.escape(existing_rid)}"',
                rels_str,
            )
            if rel_m:
                tgt = rel_m.group(1).strip()
                zip_sheet_path = (
                    tgt.lstrip("/")
                    if tgt.startswith("/")
                    else posixpath.normpath(posixpath.join("xl", tgt))
                )
                reusing_existing = True
                if 'state="veryHidden"' not in sh_tag:
                    if re.search(r'\bstate="[^"]*"', sh_tag):
                        fixed_sh = re.sub(
                            r'\bstate="[^"]*"', 'state="veryHidden"', sh_tag
                        )
                    elif sh_tag.endswith("/>"):
                        fixed_sh = sh_tag[:-2] + ' state="veryHidden"/>'
                    else:
                        fixed_sh = sh_tag[:-1] + ' state="veryHidden">'
                    wb_str = (
                        wb_str[: existing_sheet_m.start()]
                        + fixed_sh
                        + wb_str[existing_sheet_m.end() :]
                    )

    if not reusing_existing:
        sheet_nums: list[int] = []
        for info, _ in entries:
            m = re.match(r"^xl/worksheets/sheet(\d+)\.xml$", info.filename)
            if m:
                sheet_nums.append(int(m.group(1)))
        for m in re.finditer(r"worksheets/sheet(\d+)\.xml", rels_str):
            sheet_nums.append(int(m.group(1)))
        next_file_idx = max(sheet_nums, default=0) + 1
        rel_target = f"worksheets/sheet{next_file_idx}.xml"
        zip_sheet_path = f"xl/{rel_target}"

        rids = [int(m.group(1)) for m in re.finditer(r'\bId="rId(\d+)"', rels_str)]
        new_rid = f"rId{max(rids, default=0) + 1}"

        sheet_ids = [
            int(m.group(1)) for m in re.finditer(r'\bsheetId="(\d+)"', wb_str)
        ]
        new_sheet_id = max(sheet_ids, default=0) + 1

        wb_open_m = re.search(r"<workbook\b[^>]*>", wb_str)
        if wb_open_m and "xmlns:r=" not in wb_open_m.group(0):
            old_open = wb_open_m.group(0)
            new_open = old_open[:-1] + f' xmlns:r="{NS["r"]}">'
            wb_str = wb_str[: wb_open_m.start()] + new_open + wb_str[wb_open_m.end() :]

        sheet_tag = (
            f'<sheet name="{html.escape(spill_name, quote=True)}" '
            f'sheetId="{new_sheet_id}" state="veryHidden" r:id="{new_rid}"/>'
        )
        wb_str = wb_str.replace("</sheets>", f"{sheet_tag}</sheets>", 1)

        rel_tag = (
            f'<Relationship Id="{new_rid}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="{rel_target}"/>'
        )
        rels_str = rels_str.replace("</Relationships>", f"{rel_tag}</Relationships>", 1)

    # Build row-major worksheet XML (ECMA-376 strict ascending row and col order)
    num_lists = len(dv_spill_entries)
    max_rows = max((len(lst) for _, lst in dv_spill_entries), default=1)
    last_col_let = _idx_to_col_letters(num_lists)
    row_xml_chunks: list[str] = []
    for r_idx in range(1, max_rows + 1):
        cell_chunks: list[str] = []
        for c_idx in range(1, num_lists + 1):
            _, lst = dv_spill_entries[c_idx - 1]
            if r_idx <= len(lst):
                val = lst[r_idx - 1]
                c_ref = f"{_idx_to_col_letters(c_idx)}{r_idx}"
                sp_attr = (
                    ' xml:space="preserve"'
                    if (val != val.strip() or "  " in val or "\n" in val)
                    else ""
                )
                esc_val = html.escape(val, quote=False)
                cell_chunks.append(
                    f'<c r="{c_ref}" t="inlineStr"><is><t{sp_attr}>{esc_val}</t></is></c>'
                )
        if cell_chunks:
            row_xml_chunks.append(f'<row r="{r_idx}">{"".join(cell_chunks)}</row>')

    ws_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<dimension ref="A1:{last_col_let}{max_rows}"/>'
        f'<sheetData>{"".join(row_xml_chunks)}</sheetData>'
        "</worksheet>"
    ).encode("utf-8")

    esc_sheet_ref = spill_name.replace("'", "''")
    for dn_n, _ in dv_spill_entries:
        wb_str = re.sub(
            rf'<definedName\b(?![^>]*\blocalSheetId=)[^>]*\bname="{re.escape(dn_n)}"[^>]*>.*?</definedName>',
            "",
            wb_str,
            flags=re.DOTALL,
        )
        wb_str = re.sub(
            rf'<definedName\b(?![^>]*\blocalSheetId=)[^>]*\bname="{re.escape(dn_n)}"[^>]*/>',
            "",
            wb_str,
        )
    dn_tags = "".join(
        f'<definedName name="{dn_n}" hidden="1">'
        f"'{esc_sheet_ref}'!${_idx_to_col_letters(idx + 1)}$1:${_idx_to_col_letters(idx + 1)}${max(1, len(lst))}"
        f"</definedName>"
        for idx, (dn_n, lst) in enumerate(dv_spill_entries)
    )
    if "</definedNames>" in wb_str:
        wb_str = wb_str.replace("</definedNames>", f"{dn_tags}</definedNames>", 1)
    elif re.search(r"<definedNames\b[^>]*/>", wb_str):
        wb_str = re.sub(
            r"<definedNames\b[^>]*/>",
            f"<definedNames>{dn_tags}</definedNames>",
            wb_str,
            count=1,
        )
    else:
        dn_block = f"<definedNames>{dn_tags}</definedNames>"
        if "</externalReferences>" in wb_str:
            wb_str = wb_str.replace(
                "</externalReferences>", f"</externalReferences>{dn_block}", 1
            )
        elif "</functionGroups>" in wb_str:
            wb_str = wb_str.replace(
                "</functionGroups>", f"</functionGroups>{dn_block}", 1
            )
        else:
            wb_str = wb_str.replace("</sheets>", f"</sheets>{dn_block}", 1)

    part_name = f"/{zip_sheet_path}"
    if part_name not in ct_str:
        ov_tag = (
            f'<Override PartName="{part_name}" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
        ct_str = ct_str.replace("</Types>", f"{ov_tag}</Types>", 1)

    updated: list[tuple[zipfile.ZipInfo, bytes]] = []
    replaced_ws = False
    for info, buf in entries:
        if info.filename == "xl/workbook.xml":
            updated.append((info, wb_str.encode("utf-8")))
        elif info.filename == "xl/_rels/workbook.xml.rels":
            updated.append((info, rels_str.encode("utf-8")))
        elif info.filename == "[Content_Types].xml":
            updated.append((info, ct_str.encode("utf-8")))
        elif info.filename == zip_sheet_path:
            updated.append((info, ws_xml))
            replaced_ws = True
        else:
            updated.append((info, buf))

    if not replaced_ws:
        new_zi = zipfile.ZipInfo(zip_sheet_path)
        new_zi.compress_type = zipfile.ZIP_DEFLATED
        updated.append((new_zi, ws_xml))
    return updated


# ── Drawing/chart processing ──


def _process_drawing(buffer: bytes, sheet_name_map: dict[str, str]) -> bytes:
    """Fix sheet name references in drawings and charts."""
    if not sheet_name_map:
        return buffer

    buf_str = buffer.decode("utf-8")
    changed = buf_str
    for old, new in sorted(sheet_name_map.items(), key=lambda x: -len(x[0])):
        changed = _safe_replace(changed, f"'{old}'!", f"'{new}'!")
        if " " not in old and not any(c in old for c in "![\\'"):
            if _needs_quoting(new):
                changed = _safe_replace(changed, f"{old}!", f"'{new}'!")
            else:
                changed = _safe_replace(changed, f"{old}!", f"{new}!")
    if changed != buf_str:
        return changed.encode("utf-8")
    return buffer


# ── Cell & Row Auto-Fit Helpers ──


def _col_letters_to_idx(letters: str) -> int:
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx


def _parse_cell_ref(ref: str) -> tuple[int, int] | None:
    m = _CELL_REF_RE.match(ref.strip().upper())
    if not m:
        return None
    return int(m.group(2)), _col_letters_to_idx(m.group(1))


def _estimate_line_excel_width(
    line: str,
    font_pt: float = 11.0,
    font_name: str = "Calibri",
    bold: bool = False,
    normal_mdw_pt: float = 5.335,
) -> float:
    """Measure single-line text width in Excel column-width (MDW) units via TrueType glyphs."""
    if not line:
        return 0.0
    w_pt = (
        measure_text_width_pt(line, font_name=font_name, font_pt=font_pt, bold=bold)
        * 1.06
    )
    return w_pt / max(1.0, normal_mdw_pt)


def _estimate_excel_width(
    text: str,
    font_pt: float = 11.0,
    font_name: str = "Calibri",
    bold: bool = False,
    normal_mdw_pt: float = 5.335,
) -> float:
    if not text:
        return 0.0
    return max(
        _estimate_line_excel_width(
            ln,
            font_pt=font_pt,
            font_name=font_name,
            bold=bold,
            normal_mdw_pt=normal_mdw_pt,
        )
        for ln in text.split("\n")
    )


def _estimate_wrapped_lines(
    text: str,
    usable_w: float,
    font_pt: float = 11.0,
    font_name: str = "Calibri",
    bold: bool = False,
    normal_mdw_pt: float = 5.335,
) -> int:
    """Estimate wrapped line count respecting space-delimited word boundaries."""
    if not text:
        return 1
    eff_usable = max(2.0, usable_w)
    space_w = _estimate_line_excel_width(
        " ",
        font_pt=font_pt,
        font_name=font_name,
        bold=bold,
        normal_mdw_pt=normal_mdw_pt,
    )
    total_lines = 0
    for para in text.split("\n"):
        if not para:
            total_lines += 1
            continue
        words = para.split(" ")
        para_lines = 1
        cur_w = 0.0
        for word in words:
            ww = _estimate_line_excel_width(
                word,
                font_pt=font_pt,
                font_name=font_name,
                bold=bold,
                normal_mdw_pt=normal_mdw_pt,
            )
            if cur_w == 0.0:
                if ww <= eff_usable:
                    cur_w = ww
                else:
                    extra = max(1, math.ceil(ww / eff_usable)) - 1
                    para_lines += extra
                    cur_w = max(0.01, ww - extra * eff_usable)
            elif cur_w + space_w + ww <= eff_usable:
                cur_w += space_w + ww
            else:
                para_lines += 1
                if ww <= eff_usable:
                    cur_w = ww
                else:
                    extra = max(1, math.ceil(ww / eff_usable)) - 1
                    para_lines += extra
                    cur_w = max(0.01, ww - extra * eff_usable)
        total_lines += max(1, para_lines)
    return max(1, total_lines)


def _si_visible_text(si: ET.Element) -> str:
    t_tag = f"{{{NS['main']}}}t"
    r_tag = f"{{{NS['main']}}}r"
    direct_t = si.find(t_tag)
    if direct_t is not None and direct_t.text:
        return direct_t.text
    return "".join(
        (rt.text or "") for r in si.findall(r_tag) for rt in r.findall(t_tag)
    )


def _extract_sst_strings(sst_bytes: bytes | None) -> list[str]:
    if not sst_bytes:
        return []
    try:
        root = safe_fromstring(sst_bytes, "xl/sharedStrings.xml")
        si_tag = f"{{{NS['main']}}}si"
        return [_si_visible_text(si) for si in root.findall(si_tag)]
    except Exception:
        return []


_XF_BLOCK_RE = re.compile(r"<xf\b(?:[^/>]|/(?!>))*(?:/>|>.*?</xf>)", re.DOTALL)
_CELLXFS_RE = re.compile(r"(<cellXfs\b[^>]*>)(.*?)(</cellXfs>)", re.DOTALL)


def _parse_styles_info(
    styles_bytes: bytes,
) -> tuple[list[float], list[str], list[bool], list[dict], list[str]] | None:
    try:
        styles_str = styles_bytes.decode("utf-8")
        root = safe_fromstring(styles_bytes, "xl/styles.xml")
    except Exception:
        return None

    m_ns = f"{{{NS['main']}}}"
    font_sizes: list[float] = []
    font_names: list[str] = []
    font_bolds: list[bool] = []
    fonts_el = root.find(f"{m_ns}fonts")
    if fonts_el is not None:
        for f_el in fonts_el.findall(f"{m_ns}font"):
            sz_el = f_el.find(f"{m_ns}sz")
            name_el = f_el.find(f"{m_ns}name")
            b_el = f_el.find(f"{m_ns}b")
            try:
                font_sizes.append(
                    float(sz_el.get("val", "11")) if sz_el is not None else 11.0
                )
            except ValueError:
                font_sizes.append(11.0)
            font_names.append(
                (name_el.get("val") or "Calibri") if name_el is not None else "Calibri"
            )
            font_bolds.append(
                b_el is not None
                and (b_el.get("val", "1").lower() not in ("0", "false", "off"))
            )
    if not font_sizes:
        font_sizes = [11.0]
        font_names = ["Calibri"]
        font_bolds = [False]

    cell_xfs_el = root.find(f"{m_ns}cellXfs")
    m_raw = _CELLXFS_RE.search(styles_str)
    if cell_xfs_el is None or m_raw is None:
        return None

    et_xfs = cell_xfs_el.findall(f"{m_ns}xf")
    raw_xfs = _XF_BLOCK_RE.findall(m_raw.group(2))
    if not et_xfs or len(et_xfs) != len(raw_xfs):
        return None

    xf_metas: list[dict] = []
    for xf in et_xfs:
        try:
            fid = int(xf.get("fontId", "0"))
        except ValueError:
            fid = 0
        align = xf.find(f"{m_ns}alignment")
        wrap = align is not None and align.get("wrapText") in ("1", "true")
        shrink = align is not None and align.get("shrinkToFit") in ("1", "true")
        xf_metas.append({"font_id": fid, "wrap": wrap, "shrink": shrink})

    return font_sizes, font_names, font_bolds, xf_metas, raw_xfs


def _clone_xf_xml(raw_xf: str, mode: str) -> str:
    """Return a cloned <xf> XML block with wrapText='1' or shrinkToFit='1'."""
    target_attr = 'shrinkToFit="1"' if mode == "shrink" else 'wrapText="1"'

    open_end = raw_xf.find(">")
    head = raw_xf[: open_end + 1]
    rest = raw_xf[open_end + 1 :]
    if "applyAlignment=" in head:
        head = re.sub(r'\bapplyAlignment="[^"]*"', 'applyAlignment="1"', head)
    elif head.endswith("/>"):
        head = head[:-2] + ' applyAlignment="1"/>'
    else:
        head = head[:-1] + ' applyAlignment="1">'

    if "<alignment" in rest:
        def _patch_align(m: re.Match) -> str:
            tag = m.group(0)
            tag = re.sub(r'\s*\bwrapText="[^"]*"', "", tag)
            tag = re.sub(r'\s*\bshrinkToFit="[^"]*"', "", tag)
            if tag.endswith("/>"):
                return tag[:-2] + f" {target_attr}/>"
            return tag[:-1] + f" {target_attr}>"

        rest = re.sub(r"<alignment\b[^>]*/?>", _patch_align, rest, count=1)
        return head + rest

    if head.endswith("/>"):
        return head[:-2] + f"><alignment {target_attr}/></xf>"
    return head + f"<alignment {target_attr}/>" + rest


def _patch_worksheet_autofit(
    ws_bytes: bytes,
    orig_sst: list[str],
    trans_sst: list[str],
    orig_inline_map: dict[str, str],
    font_sizes: list[float],
    font_names: list[str],
    font_bolds: list[bool],
    normal_mdw_pt: float,
    xf_metas: list[dict],
    get_cloned_style,
) -> bytes:
    """Inspect a worksheet's cells/merges/columns and surgically apply style & row-height updates."""
    try:
        root = safe_fromstring(ws_bytes, "worksheet")
    except Exception:
        return ws_bytes

    m_ns = f"{{{NS['main']}}}"
    fmt_pr = root.find(f"{m_ns}sheetFormatPr")
    default_col_w = 8.43
    default_row_h = 15.0
    if fmt_pr is not None:
        try:
            default_col_w = float(fmt_pr.get("defaultColWidth", "8.43"))
        except ValueError:
            pass
        try:
            default_row_h = float(fmt_pr.get("defaultRowHeight", "15.0"))
        except ValueError:
            pass

    col_ranges: list[tuple[int, int, float, float]] = []
    has_small_multicol = False
    cols_el = root.find(f"{m_ns}cols")
    if cols_el is not None:
        for col_el in cols_el.findall(f"{m_ns}col"):
            try:
                cmin = int(col_el.get("min", "0"))
                cmax = int(col_el.get("max", "0"))
                is_hidden = col_el.get("hidden") in ("1", "true")
                cw_decl = float(col_el.get("width", str(default_col_w)))
                cw_vis = 0.0 if is_hidden else cw_decl
                if cmin > 0 and cmax >= cmin:
                    col_ranges.append((cmin, cmax, cw_vis, cw_decl))
                    if 1 <= cmax - cmin <= 256 and col_el.get("width") is not None:
                        has_small_multicol = True
            except ValueError:
                continue

    def col_width_vis(c_idx: int) -> float:
        for cmin, cmax, cw_vis, _cw_decl in col_ranges:
            if cmin <= c_idx <= cmax:
                return cw_vis
        return default_col_w

    def col_width_decl(c_idx: int) -> float:
        for cmin, cmax, _cw_vis, cw_decl in col_ranges:
            if cmin <= c_idx <= cmax:
                return cw_decl
        return default_col_w

    merge_by_anchor: dict[tuple[int, int], tuple[int, int, int, int]] = {}
    occupied_coords: set[tuple[int, int]] = set()
    merges_el = root.find(f"{m_ns}mergeCells")
    if merges_el is not None:
        for mc in merges_el.findall(f"{m_ns}mergeCell"):
            ref = mc.get("ref", "")
            if ":" not in ref:
                continue
            a_str, b_str = ref.split(":", 1)
            pa, pb = _parse_cell_ref(a_str), _parse_cell_ref(b_str)
            if pa and pb:
                r1, c1 = min(pa[0], pb[0]), min(pa[1], pb[1])
                r2, c2 = max(pa[0], pb[0]), max(pa[1], pb[1])
                merge_by_anchor[(r1, c1)] = (r1, c1, r2, c2)
                for rr in range(r1, r2 + 1):
                    for cc in range(c1, c2 + 1):
                        if (rr, cc) != (r1, c1):
                            occupied_coords.add((rr, cc))

    sheet_data = root.find(f"{m_ns}sheetData")
    if sheet_data is None:
        return ws_bytes

    row_heights: dict[int, float] = {}
    hidden_rows: set[int] = set()
    candidate_cells: list[tuple[str, int, int, int, str, str]] = []

    for row_el in sheet_data.findall(f"{m_ns}row"):
        try:
            r_num = int(row_el.get("r", "0"))
        except ValueError:
            continue
        if r_num <= 0:
            continue
        if row_el.get("hidden") in ("1", "true"):
            hidden_rows.add(r_num)
            row_heights[r_num] = 0.0
            continue
        if row_el.get("ht") is not None:
            try:
                row_heights[r_num] = float(row_el.get("ht", str(default_row_h)))
            except ValueError:
                row_heights[r_num] = default_row_h

        for c_el in row_el.findall(f"{m_ns}c"):
            c_ref = c_el.get("r", "")
            rc = _parse_cell_ref(c_ref)
            if not rc:
                continue
            r_idx, c_idx = rc
            c_type = c_el.get("t", "")
            v_el = c_el.find(f"{m_ns}v")
            f_el = c_el.find(f"{m_ns}f")
            is_el = c_el.find(f"{m_ns}is")

            has_val = (
                (v_el is not None and bool((v_el.text or "").strip()))
                or f_el is not None
                or is_el is not None
            )
            if has_val:
                occupied_coords.add((r_idx, c_idx))

            try:
                s_idx = int(c_el.get("s", "0"))
            except ValueError:
                s_idx = 0

            if c_type == "s" and v_el is not None and (v_el.text or "").strip().isdigit():
                sst_i = int(v_el.text.strip())
                if 0 <= sst_i < len(trans_sst):
                    new_t = trans_sst[sst_i]
                    old_t = orig_sst[sst_i] if sst_i < len(orig_sst) else new_t
                    if new_t and new_t != old_t:
                        candidate_cells.append((c_ref, r_idx, c_idx, s_idx, old_t, new_t))
            elif c_type == "inlineStr" and is_el is not None:
                new_t = _si_visible_text(is_el)
                old_t = orig_inline_map.get(c_ref, new_t)
                if new_t and new_t != old_t:
                    candidate_cells.append((c_ref, r_idx, c_idx, s_idx, old_t, new_t))

    if not candidate_cells:
        return ws_bytes

    cell_style_updates: dict[str, int] = {}
    row_ht_updates: dict[int, float] = {}

    for c_ref, r_idx, c_idx, s_idx, old_t, new_t in candidate_cells:
        r1, c1, r2, c2 = merge_by_anchor.get((r_idx, c_idx), (r_idx, c_idx, r_idx, c_idx))
        is_merged = (c2 > c1) or (r2 > r1)
        eff_vis_w = sum(col_width_vis(cc) for cc in range(c1, c2 + 1))
        eff_decl_w = sum(col_width_decl(cc) for cc in range(c1, c2 + 1))
        col_is_hidden = eff_vis_w <= 0.5
        eff_w = eff_decl_w if col_is_hidden else eff_vis_w
        if eff_w <= 0.5:
            continue

        meta = xf_metas[s_idx] if 0 <= s_idx < len(xf_metas) else {"font_id": 0, "wrap": False, "shrink": False}
        font_id = meta["font_id"]
        font_pt = font_sizes[font_id] if 0 <= font_id < len(font_sizes) else 11.0
        font_name = font_names[font_id] if 0 <= font_id < len(font_names) else "Calibri"
        font_bold = font_bolds[font_id] if 0 <= font_id < len(font_bolds) else False
        already_wrapped = meta["wrap"]
        has_right_neighbor = (r1, c2 + 1) in occupied_coords

        src_w = _estimate_excel_width(
            old_t,
            font_pt=font_pt,
            font_name=font_name,
            bold=font_bold,
            normal_mdw_pt=normal_mdw_pt,
        )
        dst_w = _estimate_excel_width(
            new_t,
            font_pt=font_pt,
            font_name=font_name,
            bold=font_bold,
            normal_mdw_pt=normal_mdw_pt,
        )

        # Preserve unmerged spillover banners on narrow grid-paper columns when
        # the right-hand cells are empty and the original JP text also spilled.
        if not (
            is_merged
            or already_wrapped
            or has_right_neighbor
            or (eff_w >= 7.0 and src_w <= eff_w * 1.35)
        ):
            continue

        usable_w = max(2.0, eff_w - 1.5)
        explicit_lines = new_t.split("\n")
        est_lines = _estimate_wrapped_lines(
            new_t,
            usable_w,
            font_pt=font_pt,
            font_name=font_name,
            bold=font_bold,
            normal_mdw_pt=normal_mdw_pt,
        )
        line_h_pt = font_pt * 1.45
        visible_rows = [rr for rr in range(r1, r2 + 1) if rr not in hidden_rows]
        if not visible_rows:
            continue
        sum_existing_h = sum(
            0.0
            if rr in hidden_rows
            else max(row_ht_updates.get(rr, 0.0), row_heights.get(rr, default_row_h))
            for rr in range(r1, r2 + 1)
        )

        def _distribute_height_deficit(deficit: float) -> None:
            per_row = round(deficit / len(visible_rows), 2)
            allocated = 0.0
            for idx_r, rr in enumerate(visible_rows):
                add_h = round(deficit - allocated, 2) if idx_r == len(visible_rows) - 1 else per_row
                allocated += add_h
                cur_rr = max(
                    row_ht_updates.get(rr, 0.0),
                    row_heights.get(rr, default_row_h),
                )
                row_ht_updates[rr] = round(cur_rr + add_h, 2)

        if already_wrapped:
            if not col_is_hidden and est_lines >= 2:
                needed_h = min(est_lines, 14) * line_h_pt + 4.5
                if needed_h > sum_existing_h + 1.0:
                    _distribute_height_deficit(needed_h - sum_existing_h)
        elif dst_w > usable_w:
            ratio = dst_w / usable_w
            if len(explicit_lines) == 1 and ratio <= 1.65 and usable_w >= 8.0:
                if not meta["shrink"]:
                    cell_style_updates[c_ref] = get_cloned_style(s_idx, "shrink")
            else:
                cell_style_updates[c_ref] = get_cloned_style(s_idx, "wrap")
                if not col_is_hidden:
                    needed_h = min(max(2, est_lines), 14) * line_h_pt + 4.5
                    if needed_h > sum_existing_h + 1.0:
                        _distribute_height_deficit(needed_h - sum_existing_h)

    if not cell_style_updates and not row_ht_updates and not has_small_multicol:
        return ws_bytes

    ws_str = ws_bytes.decode("utf-8")

    if has_small_multicol:
        def _expand_col_tag(m: re.Match) -> str:
            tag = m.group(0)
            m_min = re.search(r'\bmin="(\d+)"', tag)
            m_max = re.search(r'\bmax="(\d+)"', tag)
            if not m_min or not m_max or 'width="' not in tag:
                return tag
            cmin, cmax = int(m_min.group(1)), int(m_max.group(1))
            if not (1 <= cmax - cmin <= 256):
                return tag
            out_tags = []
            for cc in range(cmin, cmax + 1):
                t_cc = re.sub(r'\bmin="\d+"', f'min="{cc}"', tag, count=1)
                t_cc = re.sub(r'\bmax="\d+"', f'max="{cc}"', t_cc, count=1)
                out_tags.append(t_cc)
            return "".join(out_tags)

        ws_str = re.sub(r"<col\b[^>]*/>", _expand_col_tag, ws_str)

    if cell_style_updates:
        def _patch_c_tag(m: re.Match) -> str:
            tag = m.group(0)
            ref = m.group(1)
            new_s = cell_style_updates.get(ref)
            if new_s is None:
                return tag
            if re.search(r'\bs="[^"]*"', tag):
                return re.sub(r'\bs="[^"]*"', f's="{new_s}"', tag, count=1)
            return tag.replace(f'r="{ref}"', f'r="{ref}" s="{new_s}"', 1)

        ws_str = re.sub(r'<c\b[^>]*\br="([A-Z]+\d+)"[^>]*/?>', _patch_c_tag, ws_str)

    if row_ht_updates:
        def _patch_row_tag(m: re.Match) -> str:
            tag = m.group(0)
            r_num = int(m.group(1))
            new_ht = row_ht_updates.get(r_num)
            if new_ht is None:
                return tag
            ht_val = f"{new_ht:.2f}".rstrip("0").rstrip(".")
            if re.search(r'\bht="[^"]*"', tag):
                tag = re.sub(r'\bht="[^"]*"', f'ht="{ht_val}"', tag, count=1)
            else:
                tag = tag.replace(f'r="{r_num}"', f'r="{r_num}" ht="{ht_val}"', 1)
            if re.search(r'\bcustomHeight="[^"]*"', tag):
                tag = re.sub(r'\bcustomHeight="[^"]*"', 'customHeight="1"', tag, count=1)
            else:
                tag = tag.replace(f'ht="{ht_val}"', f'ht="{ht_val}" customHeight="1"', 1)
            return tag

        ws_str = re.sub(r'<row\b[^>]*\br="(\d+)"[^>]*>', _patch_row_tag, ws_str)

    return ws_str.encode("utf-8")


def _extract_inline_str_map(ws_bytes: bytes) -> dict[str, str]:
    if b"inlineStr" not in ws_bytes:
        return {}
    try:
        root = safe_fromstring(ws_bytes, "worksheet")
        m_ns = f"{{{NS['main']}}}"
        out: dict[str, str] = {}
        for c_el in root.iter(f"{m_ns}c"):
            if c_el.get("t") == "inlineStr":
                ref = c_el.get("r", "")
                is_el = c_el.find(f"{m_ns}is")
                if ref and is_el is not None:
                    out[ref] = _si_visible_text(is_el)
        return out
    except Exception:
        return {}


def _autofit_xlsx_entries(
    entries: list[tuple[zipfile.ZipInfo, bytes]],
    orig_sst: list[str],
    orig_inline_by_sheet: dict[str, dict[str, str]],
) -> list[tuple[zipfile.ZipInfo, bytes]]:
    """Pure post-pass over buffered ZIP entries to auto-fit styles and row heights."""
    by_name = {info.filename: buf for info, buf in entries}
    if "xl/styles.xml" not in by_name:
        return entries

    parsed_styles = _parse_styles_info(by_name["xl/styles.xml"])
    if parsed_styles is None:
        return entries
    font_sizes, font_names, font_bolds, xf_metas, raw_xfs = parsed_styles
    normal_mdw_pt = excel_max_digit_width_pt(
        font_names[0] if font_names else "Calibri",
        font_sizes[0] if font_sizes else 11.0,
        bold=font_bolds[0] if font_bolds else False,
    )
    trans_sst = _extract_sst_strings(by_name.get("xl/sharedStrings.xml"))

    cloned_map: dict[tuple[int, str], int] = {}
    appended_raw_xfs: list[str] = []

    def get_cloned_style(base_s: int, mode: str) -> int:
        safe_s = base_s if 0 <= base_s < len(raw_xfs) else 0
        key = (safe_s, mode)
        if key not in cloned_map:
            new_idx = len(raw_xfs) + len(appended_raw_xfs)
            appended_raw_xfs.append(_clone_xf_xml(raw_xfs[safe_s], mode))
            cloned_map[key] = new_idx
        return cloned_map[key]

    updated_sheets: dict[str, bytes] = {}
    for info, buf in entries:
        fn = info.filename
        if fn.startswith("xl/worksheets/") and fn.endswith(".xml"):
            updated_sheets[fn] = _patch_worksheet_autofit(
                buf,
                orig_sst,
                trans_sst,
                orig_inline_by_sheet.get(fn, {}),
                font_sizes,
                font_names,
                font_bolds,
                normal_mdw_pt,
                xf_metas,
                get_cloned_style,
            )

    if appended_raw_xfs:
        styles_str = by_name["xl/styles.xml"].decode("utf-8")
        new_total = len(raw_xfs) + len(appended_raw_xfs)

        def _inject_clones(m: re.Match) -> str:
            open_tag = m.group(1)
            if re.search(r'\bcount="[^"]*"', open_tag):
                open_tag = re.sub(r'\bcount="[^"]*"', f'count="{new_total}"', open_tag, count=1)
            else:
                open_tag = open_tag[:-1] + f' count="{new_total}">'
            return open_tag + m.group(2) + "".join(appended_raw_xfs) + m.group(3)

        by_name["xl/styles.xml"] = _CELLXFS_RE.sub(
            _inject_clones, styles_str, count=1
        ).encode("utf-8")

    return [
        (
            info,
            updated_sheets.get(
                info.filename,
                by_name["xl/styles.xml"]
                if info.filename == "xl/styles.xml"
                else buf,
            ),
        )
        for info, buf in entries
    ]


# ── Main entry point ──


# ── DrawingML Shape/Textbox Auto-Fit (xl/drawings/drawing*.xml) ──

_EMU_PER_PT = 12700.0
_XDR_DEFAULT_LR_INS = 91440
_XDR_DEFAULT_TB_INS = 45720


def _read_ws_grid_metrics(ws_bytes: bytes, normal_mdw_pt: float) -> tuple[float, float, dict[int, float], dict[int, float]]:
    """Return `(default_col_emu, default_row_emu, col_emu_by_0idx, row_emu_by_0idx)`."""
    m_ns = f"{{{NS['main']}}}"
    default_col_w = 8.43
    default_row_h = 15.0
    col_map: dict[int, float] = {}
    row_map: dict[int, float] = {}
    try:
        root = safe_fromstring(ws_bytes, "worksheet-grid")
        fmt_pr = root.find(f"{m_ns}sheetFormatPr")
        if fmt_pr is not None:
            if fmt_pr.get("defaultColWidth"):
                default_col_w = float(fmt_pr.get("defaultColWidth", "8.43"))
            if fmt_pr.get("defaultRowHeight"):
                default_row_h = float(fmt_pr.get("defaultRowHeight", "15.0"))
        cols_el = root.find(f"{m_ns}cols")
        if cols_el is not None:
            for col in cols_el.findall(f"{m_ns}col"):
                try:
                    cmin = int(col.get("min", "0"))
                    cmax = int(col.get("max", "0"))
                    cw = 0.0 if col.get("hidden") in ("1", "true") else float(col.get("width", str(default_col_w)))
                    cw_emu = max(0.0, (cw * normal_mdw_pt + 3.75) * _EMU_PER_PT)
                    for c1 in range(cmin, min(cmax, cmin + 512) + 1):
                        col_map[c1 - 1] = cw_emu
                except ValueError:
                    continue
        sd = root.find(f"{m_ns}sheetData")
        if sd is not None:
            for row in sd.findall(f"{m_ns}row"):
                try:
                    r1 = int(row.get("r", "0"))
                    if r1 > 0 and row.get("ht"):
                        rh = 0.0 if row.get("hidden") in ("1", "true") else float(row.get("ht", str(default_row_h)))
                        row_map[r1 - 1] = max(0.0, rh * _EMU_PER_PT)
                except ValueError:
                    continue
    except Exception:
        pass
    def_col_emu = max(12700.0, (default_col_w * normal_mdw_pt + 3.75) * _EMU_PER_PT)
    def_row_emu = max(12700.0, default_row_h * _EMU_PER_PT)
    return def_col_emu, def_row_emu, col_map, row_map


def _anchor_span_emu(
    anchor: ET.Element,
    grid_metrics: tuple[float, float, dict[int, float], dict[int, float]],
) -> tuple[float, float]:
    """Compute `(cx_emu, cy_emu)` for `twoCellAnchor`, `oneCellAnchor`, or `absoluteAnchor`."""
    xdr_ns = f"{{{NS['xdr']}}}"
    tag_local = anchor.tag.split("}", 1)[-1] if "}" in anchor.tag else anchor.tag
    if tag_local in ("oneCellAnchor", "absoluteAnchor"):
        ext = anchor.find(f"{xdr_ns}ext")
        if ext is not None:
            try:
                return float(ext.get("cx", "0")), float(ext.get("cy", "0"))
            except ValueError:
                return 0.0, 0.0
        return 0.0, 0.0

    def_c, def_r, col_map, row_map = grid_metrics

    def _read_pt(marker: ET.Element | None) -> tuple[int, float, int, float] | None:
        if marker is None:
            return None
        try:
            c = int((marker.findtext(f"{xdr_ns}col") or "0").strip())
            co = float((marker.findtext(f"{xdr_ns}colOff") or "0").strip())
            r = int((marker.findtext(f"{xdr_ns}row") or "0").strip())
            ro = float((marker.findtext(f"{xdr_ns}rowOff") or "0").strip())
            return c, co, r, ro
        except ValueError:
            return None

    fp = _read_pt(anchor.find(f"{xdr_ns}from"))
    tp = _read_pt(anchor.find(f"{xdr_ns}to"))
    if fp is None or tp is None:
        return 0.0, 0.0
    fc, fco, fr, fro = fp
    tc, tco, tr, tro = tp

    if tc == fc:
        cx = tco - fco
    elif tc > fc:
        cx = (col_map.get(fc, def_c) - fco) + sum(col_map.get(cc, def_c) for cc in range(fc + 1, tc)) + tco
    else:
        cx = 0.0

    if tr == fr:
        cy = tro - fro
    elif tr > fr:
        cy = (row_map.get(fr, def_r) - fro) + sum(row_map.get(rr, def_r) for rr in range(fr + 1, tr)) + tro
    else:
        cy = 0.0

    return max(0.0, cx), max(0.0, cy)


def _measure_xdr_txbody(tx_body: ET.Element, avail_w_pt: float) -> tuple[float, float, float]:
    """Return `(wrapped_h_pt, max_word_w_pt, max_font_pt)` for DrawingML `<xdr:txBody>`."""
    a_ns = f"{{{NS['a']}}}"
    total_h = 0.0
    max_word_w = 0.0
    max_font_pt = 11.0
    for p in tx_body.findall(f"{a_ns}p"):
        lines_segs: list[list[tuple[str, float, str, bool]]] = [[]]
        for child in p:
            if child.tag == f"{a_ns}br":
                lines_segs.append([])
            elif child.tag == f"{a_ns}r":
                t_el = child.find(f"{a_ns}t")
                txt = (t_el.text or "") if t_el is not None else ""
                if not txt:
                    continue
                rpr = child.find(f"{a_ns}rPr")
                fp = 11.0
                fn = "Calibri"
                bold = False
                if rpr is not None:
                    sz = rpr.get("sz", "")
                    if sz.isdigit():
                        fp = int(sz) / 100.0
                    bold = rpr.get("b") in ("1", "true")
                    lat = rpr.find(f"{a_ns}latin")
                    if lat is not None and lat.get("typeface"):
                        fn = lat.get("typeface", "Calibri")
                max_font_pt = max(max_font_pt, fp)
                lines_segs[-1].append((txt, fp, fn, bold))

        for segs in lines_segs:
            if not segs:
                continue
            line_txt = "".join(t for t, _, _, _ in segs)
            fp = max(f for _, f, _, _ in segs)
            fn = segs[0][2]
            bold = any(b for _, _, _, b in segs)
            words = [w for w in line_txt.split() if w]
            space_w = measure_text_width_pt(" ", font_name=fn, font_pt=fp, bold=bold)
            cur_w = 0.0
            n_lines = 1
            cap = max(8.0, avail_w_pt)
            for w in words:
                ww = measure_text_width_pt(w, font_name=fn, font_pt=fp, bold=bold)
                max_word_w = max(max_word_w, ww)
                if cur_w == 0.0:
                    if ww <= cap:
                        cur_w = ww
                    else:
                        extra = max(1, math.ceil(ww / cap)) - 1
                        n_lines += extra
                        cur_w = max(0.01, ww - extra * cap)
                elif cur_w + space_w + ww <= cap:
                    cur_w += space_w + ww
                else:
                    n_lines += 1
                    cur_w = ww
            total_h += n_lines * (fp * 1.28)
    return total_h, max_word_w, max_font_pt


def _scale_xdr_txbody(tx_body: ET.Element, scale: float, default_sz: int = 1100) -> int:
    a_ns = f"{{{NS['a']}}}"
    scaled = 0
    for r in tx_body.iter(f"{a_ns}r"):
        if not any((t.text or "") for t in r.findall(f"{a_ns}t")):
            continue
        rpr = r.find(f"{a_ns}rPr")
        orig_sz = default_sz
        if rpr is not None and (rpr.get("sz") or "").isdigit():
            orig_sz = int(rpr.get("sz", str(default_sz)))
        new_sz = max(650, int(round(orig_sz * scale)))
        if new_sz < orig_sz:
            if rpr is None:
                rpr = ET.Element(f"{a_ns}rPr")
                r.insert(0, rpr)
            rpr.set("sz", str(new_sz))
            scaled += 1
    for ln_spc in tx_body.iter(f"{a_ns}lnSpc"):
        spc_pts = ln_spc.find(f"{a_ns}spcPts")
        if spc_pts is not None and (spc_pts.get("val") or "").isdigit():
            spc_pts.set("val", str(max(750, int(round(int(spc_pts.get("val", "0")) * scale)))))
    return scaled


def _set_xdr_norm_autofit(body_pr: ET.Element, font_scale_pct: int | None = None) -> None:
    a_ns = f"{{{NS['a']}}}"
    autofit_tags = {f"{a_ns}noAutofit", f"{a_ns}normAutofit", f"{a_ns}spAutoFit"}
    for child in list(body_pr):
        if child.tag in autofit_tags:
            body_pr.remove(child)
    norm_el = ET.Element(f"{a_ns}normAutofit")
    if font_scale_pct is not None and 15 <= font_scale_pct < 100:
        norm_el.set("fontScale", str(font_scale_pct * 1000))
    insert_at = 1 if (len(body_pr) > 0 and body_pr[0].tag == f"{a_ns}prstTxWarp") else 0
    body_pr.insert(insert_at, norm_el)


def _build_drawing_to_ws_map(by_name: dict[str, bytes]) -> dict[str, str]:
    rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    mapping: dict[str, str] = {}
    for fn, buf in by_name.items():
        if not (fn.startswith("xl/worksheets/_rels/") and fn.endswith(".rels")):
            continue
        ws_name = fn.replace("xl/worksheets/_rels/", "xl/worksheets/")[:-5]
        if ws_name not in by_name:
            continue
        try:
            r_root = safe_fromstring(buf, fn)
            for rel in r_root.findall(f"{{{rel_ns}}}Relationship"):
                if rel.get("Type", "").endswith("/drawing"):
                    tgt = (rel.get("Target") or "").strip()
                    if not tgt:
                        continue
                    norm = (
                        tgt.lstrip("/")
                        if tgt.startswith("/")
                        else posixpath.normpath(posixpath.join("xl/worksheets", tgt))
                    )
                    mapping[norm] = ws_name
        except Exception:
            continue
    return mapping


def _iter_xdr_shapes_with_bounds(
    root: ET.Element,
    grid_metrics: tuple[float, float, dict[int, float], dict[int, float]] | None = None,
) -> list[tuple[ET.Element, float, float]]:
    """Collect `(sp_el, bound_cx_emu, bound_cy_emu)` walking anchors and nested `grpSp`."""
    xdr_ns = f"{{{NS['xdr']}}}"
    a_ns = f"{{{NS['a']}}}"
    out: list[tuple[ET.Element, float, float]] = []

    def _walk(node: ET.Element, bound_cx: float, bound_cy: float, sx: float, sy: float) -> None:
        for child in node:
            local = child.tag.split("}", 1)[-1] if "}" in child.tag else child.tag
            if local == "grpSp":
                c_cx, c_cy, c_sx, c_sy = bound_cx, bound_cy, sx, sy
                xfrm = child.find(f"{xdr_ns}grpSpPr/{a_ns}xfrm")
                if xfrm is not None:
                    ext = xfrm.find(f"{a_ns}ext")
                    ch_ext = xfrm.find(f"{a_ns}chExt")
                    if ext is not None and (ext.get("cx") or "").isdigit() and (ext.get("cy") or "").isdigit():
                        c_cx = float(ext.get("cx", "0")) * sx
                        c_cy = float(ext.get("cy", "0")) * sy
                        if ch_ext is not None and (ch_ext.get("cx") or "").isdigit() and (ch_ext.get("cy") or "").isdigit():
                            ch_cx = float(ch_ext.get("cx", "0"))
                            ch_cy = float(ch_ext.get("cy", "0"))
                            if ch_cx > 0:
                                c_sx = sx * (float(ext.get("cx", "0")) / ch_cx)
                            if ch_cy > 0:
                                c_sy = sy * (float(ext.get("cy", "0")) / ch_cy)
                _walk(child, c_cx, c_cy, c_sx, c_sy)
            elif local == "sp":
                if child.find(f"{xdr_ns}txBody") is None:
                    continue
                sp_ext = child.find(f"{xdr_ns}spPr/{a_ns}xfrm/{a_ns}ext")
                if sp_ext is not None and (sp_ext.get("cx") or "").isdigit() and (sp_ext.get("cy") or "").isdigit():
                    scx = float(sp_ext.get("cx", "0")) * sx
                    scy = float(sp_ext.get("cy", "0")) * sy
                    if scx > 0 and scy > 0:
                        out.append((child, scx, scy))
                        continue
                out.append((child, bound_cx, bound_cy))

    for anchor in list(root):
        a_local = anchor.tag.split("}", 1)[-1] if "}" in anchor.tag else anchor.tag
        if a_local not in ("twoCellAnchor", "oneCellAnchor", "absoluteAnchor"):
            continue
        cx, cy = _anchor_span_emu(anchor, grid_metrics) if grid_metrics is not None else (0.0, 0.0)
        _walk(anchor, cx, cy, 1.0, 1.0)
    return out


def _autofit_xlsx_drawings(
    entries: list[tuple[zipfile.ZipInfo, bytes]],
    orig_drawing_texts: dict[str, list[str]],
) -> list[tuple[zipfile.ZipInfo, bytes]]:
    """Auto-fit translated DrawingML shapes/textboxes inside `xl/drawings/drawing*.xml`."""
    by_name = {info.filename: buf for info, buf in entries}
    drawing_files = [
        fn
        for fn in by_name
        if fn.startswith("xl/drawings/") and fn.endswith(".xml") and fn in orig_drawing_texts
    ]
    if not drawing_files:
        return entries

    normal_mdw_pt = excel_max_digit_width_pt("Calibri", 11.0, bold=False)
    if "xl/styles.xml" in by_name:
        parsed_s = _parse_styles_info(by_name["xl/styles.xml"])
        if parsed_s is not None:
            fs, fnames, fbolds, _, _ = parsed_s
            normal_mdw_pt = excel_max_digit_width_pt(fnames[0], fs[0], bold=fbolds[0])

    dwg_to_ws = _build_drawing_to_ws_map(by_name)
    xdr_ns = f"{{{NS['xdr']}}}"
    a_ns = f"{{{NS['a']}}}"
    updated: dict[str, bytes] = {}

    for dwg_fn in drawing_files:
        ws_fn = dwg_to_ws.get(dwg_fn)
        if not ws_fn or ws_fn not in by_name:
            continue
        grid_metrics = _read_ws_grid_metrics(by_name[ws_fn], normal_mdw_pt)
        buf = by_name[dwg_fn]
        orig_texts = orig_drawing_texts[dwg_fn]
        try:
            register_document_namespaces(buf)
            root = safe_fromstring(buf, dwg_fn)
            changed = 0
            for idx, (sp_el, cx, cy) in enumerate(_iter_xdr_shapes_with_bounds(root, grid_metrics)):
                tx_body = sp_el.find(f"{xdr_ns}txBody")
                if tx_body is None:
                    continue
                cur_txt = "".join(t.text or "" for t in tx_body.iter(f"{a_ns}t"))
                orig_txt = orig_texts[idx] if idx < len(orig_texts) else cur_txt
                if not cur_txt.strip() or cur_txt == orig_txt or cx <= 0 or cy <= 0:
                    continue
                body_pr = tx_body.find(f"{a_ns}bodyPr")
                l_ins = int(body_pr.get("lIns", str(_XDR_DEFAULT_LR_INS))) if (body_pr is not None and (body_pr.get("lIns") or "").lstrip("-").isdigit()) else _XDR_DEFAULT_LR_INS
                r_ins = int(body_pr.get("rIns", str(_XDR_DEFAULT_LR_INS))) if (body_pr is not None and (body_pr.get("rIns") or "").lstrip("-").isdigit()) else _XDR_DEFAULT_LR_INS
                t_ins = int(body_pr.get("tIns", str(_XDR_DEFAULT_TB_INS))) if (body_pr is not None and (body_pr.get("tIns") or "").lstrip("-").isdigit()) else _XDR_DEFAULT_TB_INS
                b_ins = int(body_pr.get("bIns", str(_XDR_DEFAULT_TB_INS))) if (body_pr is not None and (body_pr.get("bIns") or "").lstrip("-").isdigit()) else _XDR_DEFAULT_TB_INS
                avail_w = max(8.0, (cx - l_ins - r_ins) / _EMU_PER_PT)
                avail_h = max(8.0, (cy - t_ins - b_ins) / _EMU_PER_PT)

                wrapped_h, max_word_w, max_font_pt = _measure_xdr_txbody(tx_body, avail_w)
                if wrapped_h <= avail_h and max_word_w <= avail_w:
                    continue
                min_s = max(0.55, min(1.0, 6.5 / max(6.5, max_font_pt)))
                h_s = math.sqrt(avail_h / wrapped_h) * 0.96 if wrapped_h > avail_h else 0.96
                w_s = (avail_w / max_word_w) * 0.96 if max_word_w > avail_w else 0.96
                s = min(0.96, max(min_s, min(h_s, w_s)))
                best_s: float | None = None
                while s >= min_s - 1e-6:
                    eff_s = max(min_s, s)
                    probe = copy.deepcopy(tx_body)
                    _scale_xdr_txbody(probe, eff_s)
                    wh_p, mw_p, _ = _measure_xdr_txbody(probe, avail_w)
                    if wh_p <= avail_h * 0.98:
                        if best_s is None:
                            best_s = eff_s
                        if mw_p <= avail_w * 0.99:
                            best_s = eff_s
                            break
                    if eff_s <= min_s + 1e-6:
                        break
                    s *= 0.92
                final_s = best_s if best_s is not None else min_s
                n_sc = _scale_xdr_txbody(tx_body, final_s)
                if body_pr is not None:
                    _set_xdr_norm_autofit(
                        body_pr, max(15, min(95, int(round(final_s * 100)))) if n_sc == 0 else None
                    )
                changed += 1

            if changed > 0:
                updated[dwg_fn] = preserve_xml_declaration(root, buf)
        except Exception as exc:
            logger.warning("XLSX drawing auto-fit failed for %s: %s", dwg_fn, exc)
        finally:
            ET.register_namespace("", NS["main"])

    if not updated:
        return entries
    return [(info, updated.get(info.filename, buf)) for info, buf in entries]


def reconstruct_xlsx(
    file_path: str,
    segments: list[dict],
    output_path: str,
    target_lang: str | None = None,
    translate_embedded_images: bool = False,
    source_lang: str = "auto",
    image_translate_fn: Callable[..., Any] | None = None,
) -> str:
    """Deterministic XLSX reconstruction.

    Strategy: Read original ZIP → process each entry → spill oversized DVs → patch docProps → auto-fit → write new ZIP.
    All formatting, images, charts, and structure are preserved.

    Args:
        file_path: Path to original .xlsx file.
        segments: Translated segments with 'text' and 'translated_text'.
        output_path: Target output path.
        target_lang: Optional explicit target language code (defaults to settings.TARGET_LANG).

    Returns:
        Path to reconstructed file.
    """
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    raw_tmap = build_translation_map(segments)
    eff_target_lang = resolve_effective_target_lang(
        target_lang, raw_tmap, default_lang=getattr(settings, "TARGET_LANG", "vi")
    )
    if not raw_tmap and _is_cjk_lang(eff_target_lang) and not translate_embedded_images:
        shutil.copy2(file_path, output_path)
        return output_path

    tmap = {
        src: _normalize_jp_punctuation(dst, eff_target_lang)
        for src, dst in raw_tmap.items()
    }

    replaced = 0

    # Pre-pass: build sheet name map for cross-reference fixing
    sheet_name_map = _build_sheet_name_map(file_path, tmap) if tmap else {}

    orig_sst: list[str] = []
    orig_inline_by_sheet: dict[str, dict[str, str]] = {}
    orig_drawing_texts: dict[str, list[str]] = {}
    buffered_entries: list[tuple[zipfile.ZipInfo, bytes]] = []
    dv_spill_entries: list[tuple[str, list[str]]] = []

    with zipfile.ZipFile(file_path, "r") as zin:
        internal_dv_sheet_path: str | None = None
        if (
            "xl/workbook.xml" in zin.namelist()
            and "xl/_rels/workbook.xml.rels" in zin.namelist()
        ):
            try:
                import posixpath

                wb_raw_scan = safe_read_zip_member(zin, "xl/workbook.xml").decode(
                    "utf-8", errors="ignore"
                )
                rels_raw_scan = safe_read_zip_member(
                    zin, "xl/_rels/workbook.xml.rels"
                ).decode("utf-8", errors="ignore")
                sh_m = re.search(
                    r'<sheet\b[^>]*\bname="_InfiTrans_DV"[^>]*/?>', wb_raw_scan
                )
                if sh_m:
                    rid_m = re.search(
                        r'\b(?:[\w.-]+:)?id="([^"]+)"', sh_m.group(0)
                    )
                    if rid_m:
                        rid_val = rid_m.group(1)
                        rel_m = re.search(
                            rf'<Relationship\b[^>]*\bId="{re.escape(rid_val)}"[^>]*\bTarget="([^"]+)"',
                            rels_raw_scan,
                        ) or re.search(
                            rf'<Relationship\b[^>]*\bTarget="([^"]+)"[^>]*\bId="{re.escape(rid_val)}"',
                            rels_raw_scan,
                        )
                        if rel_m:
                            tgt_v = rel_m.group(1).strip()
                            internal_dv_sheet_path = (
                                tgt_v.lstrip("/")
                                if tgt_v.startswith("/")
                                else posixpath.normpath(posixpath.join("xl", tgt_v))
                            )
            except Exception:
                internal_dv_sheet_path = None

        for dn_name, orig_items in read_xlsx_dv_spills(zin):
            trans_items, sp_changed = _translate_dv_items(
                orig_items, tmap, eff_target_lang
            )
            if sp_changed:
                replaced += len(trans_items)
            dv_spill_entries.append((dn_name, trans_items))

        for item in zin.infolist():
            # Bounded read: the size cap applies to the compressed zip,
            # so an inflated member is only caught here.
            buffer = safe_read_zip_member(zin, item.filename)
            fn = item.filename

            if internal_dv_sheet_path and fn == internal_dv_sheet_path:
                buffered_entries.append((item, buffer))
                continue

            if fn == "xl/sharedStrings.xml":
                orig_sst = _extract_sst_strings(buffer)
            elif fn.startswith("xl/worksheets/") and fn.endswith(".xml") and b"inlineStr" in buffer:
                orig_inline_by_sheet[fn] = _extract_inline_str_map(buffer)

            # Drop calcChain.xml to force Excel to rebuild formula caches
            if fn == "xl/calcChain.xml":
                continue

            # ── Clean calcChain references from Content_Types and rels ──
            if fn == "[Content_Types].xml":
                buf_str = buffer.decode("utf-8")
                buf_str = re.sub(
                    r'<Override[^>]*PartName="/xl/calcChain\.xml"[^>]*/>', "", buf_str
                )
                buffered_entries.append((item, buf_str.encode("utf-8")))
                continue

            if fn == "xl/_rels/workbook.xml.rels":
                buf_str = buffer.decode("utf-8")
                buf_str = re.sub(
                    r'<Relationship[^>]*Target="calcChain\.xml"[^>]*/>', "", buf_str
                )
                buffered_entries.append((item, buf_str.encode("utf-8")))
                continue

            # ── Workbook.xml: sheet name translation ──
            if fn == "xl/workbook.xml":
                if tmap or sheet_name_map:
                    buffer, wb_replaced = _patch_workbook_xml(buffer, tmap, sheet_name_map)
                    replaced += wb_replaced
                buffered_entries.append((item, buffer))
                continue

            # ── Styles custom numFmt localization ──
            if fn == "xl/styles.xml":
                buffer = _patch_styles_numfmts(buffer, eff_target_lang, tmap=tmap)

            # ── Font patching (styles, all themes, sharedStrings, comments, worksheet rFont, drawings/diagrams/charts) ──
            if not _is_cjk_lang(eff_target_lang) and (
                fn in _FONT_PATCH_FILES
                or (fn.startswith("xl/theme/") and fn.endswith(".xml"))
                or (fn.startswith("xl/comments") and fn.endswith(".xml"))
                or (
                    fn.startswith(("xl/drawings/", "xl/diagrams/", "xl/charts/"))
                    and fn.endswith(".xml")
                )
                or (
                    fn.startswith("xl/worksheets/")
                    and fn.endswith(".xml")
                    and b"rFont" in buffer
                )
            ):
                buffer = _patch_japanese_fonts(buffer, fn)

            # ── Identify text-bearing XML files ──
            is_shared_strings = fn == "xl/sharedStrings.xml"
            is_worksheet = fn.startswith("xl/worksheets/") and fn.endswith(".xml")
            is_drawing = (
                fn.startswith(("xl/drawings/", "xl/diagrams/", "xl/charts/"))
            ) and fn.endswith(".xml")

            # ── Worksheet: formula ref fixing + DV/headerFooter + cached value stripping ──
            if is_worksheet:
                buffer = _process_worksheet(buffer, sheet_name_map)
                buffer, dv_hf_cnt = _process_worksheet_dvs_and_hf(
                    buffer,
                    fn,
                    tmap,
                    eff_target_lang,
                    dv_spill_entries,
                )
                replaced += dv_hf_cnt
                if b"inlineStr" not in buffer:
                    buffered_entries.append((item, buffer))
                    continue

            def _norm_punct_only(root_el: ET.Element, p_tag: str, txt_tag: str) -> int:
                if not tmap or _is_cjk_lang(eff_target_lang):
                    return 0
                xml_space_attr = "{http://www.w3.org/XML/1998/namespace}space"
                changed_n = 0
                for para_el in root_el.iter(p_tag):
                    t_els = list(para_el.iter(txt_tag))
                    full_txt = "".join((te.text or "") for te in t_els)
                    if full_txt and all(
                        ch in "・\u3000「」『』ー \t\n" for ch in full_txt
                    ):
                        for te in t_els:
                            if te.text:
                                norm_t = _normalize_jp_punctuation(
                                    te.text, eff_target_lang
                                )
                                if norm_t != te.text:
                                    te.text = norm_t
                                    if norm_t != norm_t.strip():
                                        te.set(xml_space_attr, "preserve")
                                    changed_n += 1
                return changed_n

            if (
                translate_embedded_images
                and fn.startswith("xl/media/")
                and fn.lower().endswith(_EMBEDDED_IMAGE_EXTS)
            ):
                buffer = _maybe_translate_embedded_image(
                    buffer,
                    fn,
                    source_lang=source_lang,
                    target_lang=eff_target_lang,
                    translate_fn=image_translate_fn,
                )
                buffered_entries.append((item, buffer))
                continue

            # ── Drawing/chart: sheet ref fixing + text replacement ──
            if is_drawing:
                buffer = _process_drawing(buffer, sheet_name_map)
                if tmap:
                    try:
                        register_document_namespaces(buffer)
                        root = safe_fromstring(buffer, fn)

                        if fn.startswith("xl/drawings/"):
                            xdr_txb_tag = f"{{{NS['xdr']}}}txBody"
                            a_t_tag = f"{{{NS['a']}}}t"
                            orig_drawing_texts[fn] = [
                                "".join(t.text or "" for t in sp.find(xdr_txb_tag).iter(a_t_tag))
                                for sp, _cx, _cy in _iter_xdr_shapes_with_bounds(root, None)
                            ]

                        para_tag = f"{{{NS['a']}}}p"
                        r_tag = f"{{{NS['a']}}}r"
                        t_tag = f"{{{NS['a']}}}t"
                        ns_key = "a"

                        count = replace_paragraph_runs(
                            root,
                            tmap,
                            para_tag,
                            r_tag,
                            t_tag,
                            ns_key,
                        )
                        if fn.startswith("xl/charts/"):
                            count += replace_chart_string_values(root, tmap)
                        count += _norm_punct_only(root, para_tag, t_tag)
                        if count > 0:
                            buffer = preserve_xml_declaration(root, buffer)
                            replaced += count

                    except Exception as e:
                        logger.error(f"Error parsing drawing XML {fn}: {e}")
                    finally:
                        ET.register_namespace("", NS["main"])
                buffered_entries.append((item, buffer))
                continue

            # ── Comments (xl/comments*.xml) ──
            is_comment = fn.startswith("xl/comments") and fn.endswith(".xml")
            if is_comment:
                if tmap:
                    try:
                        register_document_namespaces(buffer)
                        root = safe_fromstring(buffer, fn)

                        text_tag = f"{{{NS['main']}}}text"
                        r_tag = f"{{{NS['main']}}}r"
                        t_tag = f"{{{NS['main']}}}t"

                        count = replace_paragraph_runs(
                            root,
                            tmap,
                            text_tag,
                            r_tag,
                            t_tag,
                            "main",
                        )
                        count += _norm_punct_only(root, text_tag, t_tag)
                        if count > 0:
                            buffer = preserve_xml_declaration(root, buffer)
                            replaced += count
                    except Exception as e:
                        logger.error(f"Error processing comment XML {fn}: {e}")
                    finally:
                        ET.register_namespace("", NS["main"])
                buffered_entries.append((item, buffer))
                continue

            # ── XML text replacement (sharedStrings, inline worksheet strings) ──
            if is_shared_strings or (is_worksheet and b"inlineStr" in buffer):
                if tmap or is_shared_strings:
                    try:
                        register_document_namespaces(buffer)
                        root = safe_fromstring(buffer, fn)

                        if is_shared_strings:
                            para_tag = f"{{{NS['main']}}}si"
                        else:
                            para_tag = f"{{{NS['main']}}}is"

                        r_tag = f"{{{NS['main']}}}r"
                        t_tag = f"{{{NS['main']}}}t"
                        ns_key = "main"

                        count = (
                            replace_paragraph_runs(
                                root,
                                tmap,
                                para_tag,
                                r_tag,
                                t_tag,
                                ns_key,
                                strip_phonetic_fn=_strip_phonetic,
                            )
                            if tmap
                            else 0
                        )
                        count += _norm_punct_only(root, para_tag, t_tag)

                        if is_shared_strings:
                            _strip_all_phonetics(root)

                        if count > 0 or is_shared_strings:
                            buffer = preserve_xml_declaration(root, buffer)
                            replaced += count

                            if is_shared_strings:
                                si_tag = f"{{{NS['main']}}}si"
                                actual_count = len(list(root.iter(si_tag)))
                                buf_str = buffer.decode("utf-8")
                                buf_str = re.sub(
                                    r'(<sst\b[^>]*)\bcount="[^"]*"',
                                    f'\\1count="{actual_count}"',
                                    buf_str,
                                )
                                buf_str = re.sub(
                                    r'(<sst\b[^>]*)\buniqueCount="[^"]*"',
                                    f'\\1uniqueCount="{actual_count}"',
                                    buf_str,
                                )
                                buffer = buf_str.encode("utf-8")

                    except Exception as e:
                        logger.error(f"Error parsing XML {fn}: {e}")
                    finally:
                        ET.register_namespace("", NS["main"])

            buffered_entries.append((item, buffer))

    if dv_spill_entries:
        try:
            buffered_entries = _inject_dv_spill_sheet(
                buffered_entries, dv_spill_entries
            )
        except Exception as e:
            logger.warning(f"XLSX DV spill sheet injection skipped due to error: {e}")

    try:
        buffered_entries, dp_cnt = patch_docprops_core_and_app(
            buffered_entries,
            tmap,
            sheet_name_map=sheet_name_map,
            target_lang=eff_target_lang,
        )
        replaced += dp_cnt
    except Exception as e:
        logger.warning(f"XLSX docProps patching skipped due to error: {e}")

    try:
        buffered_entries = _autofit_xlsx_entries(
            buffered_entries, orig_sst, orig_inline_by_sheet
        )
    except Exception as e:
        logger.warning(f"XLSX auto-fit skipped due to unexpected error: {e}")

    try:
        buffered_entries = _autofit_xlsx_drawings(
            buffered_entries, orig_drawing_texts
        )
    except Exception as e:
        logger.warning(f"XLSX drawing auto-fit skipped due to unexpected error: {e}")

    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item, buffer in buffered_entries:
            zout.writestr(item, buffer)

    logger.info(f"XLSX reconstruction: {replaced} replacements → {output_path}")
    return output_path
