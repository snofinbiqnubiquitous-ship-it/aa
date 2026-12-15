"""
在庫.xlsx / 在庫.xls 読み込みおよびロット・場所照合モジュール。
G列（インデックス6）: 場所情報
H列（インデックス7）: ロット情報

対応形式:
- Excel (.xlsx): Python標準ライブラリ (zipfile + ElementTree) で高速・依存なしで読込
- Excel 97-2003 (.xls): xlrd で読込
- 基幹システム出力のTSV/CSV偽装ファイル: フォールバック読込
"""

from __future__ import annotations

import csv
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import xlrd

COL_LOCATION_IDX = 6  # G列 (0始まり)
COL_LOT_IDX = 7       # H列 (0始まり)
MIN_PREFIX_LEN = 8    # 前方一致を許可する最小桁数

INVENTORY_FILENAMES = ("在庫.xlsx", "在庫.xls")
_HEADER_KEYWORDS = {"場所", "ロケーション", "棚", "保管場所", "location", "loc", "ロット", "lot", "品番"}
_CELL_COL_PATTERN = re.compile(r"^([A-Za-z]+)")


@dataclass
class LocationMenuNode:
    """ハイフン区切りで階層化したロケーションメニューノード。"""

    label: str
    full_value: str | None = None
    children: list[LocationMenuNode] | None = None

    def __post_init__(self) -> None:
        if self.children is None:
            self.children = []


_NUM_SPLIT_PATTERN = re.compile(r"(\d+)")
_GROUP_DIGIT_HYPHEN = re.compile(r"^\d+-")
_GROUP_ALPHA1_DIGIT_HYPHEN = re.compile(r"^[A-Za-z]\d+-")
_GROUP_NE = re.compile(r"^NE", re.IGNORECASE)
_GROUP_REWORK = re.compile(r"^REWORK", re.IGNORECASE)

LOCATION_GROUP_ORDER = (
    "DC",
    "NEION",
    "REWORK",
    "その他",
)


def natural_sort_key(text: str) -> tuple[tuple[int, int | str], ...]:
    """英数字を自然順昇順で並べるソートキー（例: A-2 < A-10）。"""
    parts = _NUM_SPLIT_PATTERN.split(unicodedata.normalize("NFKC", text).strip())
    key: list[tuple[int, int | str]] = []
    for part in parts:
        if not part:
            continue
        if part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part.lower()))
    return tuple(key)


def sort_names_ascending(names: Iterable[str]) -> list[str]:
    """空文字・重複を除外して自然順昇順のリストを返す。"""
    unique: list[str] = []
    seen: set[str] = set()
    for raw in names:
        val = str(raw).strip()
        if val and val not in seen:
            seen.add(val)
            unique.append(val)
    return sorted(unique, key=natural_sort_key)


def classify_location_group(location: str) -> str:
    """場所名の先頭パターンから親メニューグループ名を判定する。"""
    norm = unicodedata.normalize("NFKC", location).strip()
    if _GROUP_DIGIT_HYPHEN.match(norm):
        return "DC"
    if _GROUP_ALPHA1_DIGIT_HYPHEN.match(norm) or _GROUP_NE.match(norm):
        return "NEION"
    if _GROUP_REWORK.match(norm):
        return "REWORK"
    return "その他"


def _build_hyphen_nodes(locations: list[str], strip_leading_segment: str = "") -> list[LocationMenuNode]:
    """ハイフン('-')区切りで再帰的にツリーノードを構築する。"""
    root_map: dict[str, dict[str, object]] = {}
    strip_upper = strip_leading_segment.upper()

    for loc in locations:
        segments = [seg.strip() for seg in loc.split("-") if seg.strip()]
        # 親グループ名と先頭セグメントが重複する場合（例: REWORK -> REWORK-01）は二重ネストを回避
        if strip_upper and len(segments) >= 2 and segments[0].upper() == strip_upper:
            segments = segments[1:]

        if len(segments) <= 1:
            node_dict = root_map.setdefault(loc, {"label": loc, "value": None, "children": {}})
            node_dict["value"] = loc
            continue

        current_map = root_map
        for seg in segments[:-1]:
            # 大文字小文字違いのプレフィックス（例: NE-01 と ne-02）を同じ小メニューに統合
            seg_key = seg.upper()
            node_dict = current_map.setdefault(seg_key, {"label": seg, "value": None, "children": {}})
            current_map = node_dict["children"]  # type: ignore[assignment]

        leaf_dict = current_map.setdefault(loc, {"label": loc, "value": None, "children": {}})
        leaf_dict["value"] = loc

    def _to_nodes(mapping: dict[str, dict[str, object]]) -> list[LocationMenuNode]:
        nodes: list[LocationMenuNode] = []
        for _key, info in sorted(mapping.items(), key=lambda kv: natural_sort_key(str(kv[1]["label"]))):
            children_map: dict[str, dict[str, object]] = info["children"]  # type: ignore[assignment]
            child_nodes = _to_nodes(children_map)
            nodes.append(
                LocationMenuNode(
                    label=str(info["label"]),
                    full_value=info["value"],  # type: ignore[arg-type]
                    children=child_nodes,
                )
            )
        return nodes

    return _to_nodes(root_map)


def build_location_tree(locations: Iterable[str]) -> list[LocationMenuNode]:
    """
    ロケーション一覧を自然順昇順に並べ、
    「数字-」「英字1文字+数字-」「REWORK」「その他」の親メニューでネストした上で、
    さらにハイフン('-')区切りで小メニュー化する。
    """
    sorted_locs = sort_names_ascending(locations)
    grouped: dict[str, list[str]] = {name: [] for name in LOCATION_GROUP_ORDER}
    for loc in sorted_locs:
        grouped[classify_location_group(loc)].append(loc)

    top_nodes: list[LocationMenuNode] = []
    for group_name in LOCATION_GROUP_ORDER:
        items = grouped[group_name]
        if not items:
            continue
        strip_prefix = "REWORK" if group_name == "REWORK" else ""
        children = _build_hyphen_nodes(items, strip_leading_segment=strip_prefix)
        top_nodes.append(
            LocationMenuNode(
                label=group_name,
                full_value=None,
                children=children,
            )
        )
    return top_nodes


@dataclass(frozen=True)
class InventoryMatchResult:
    """ロット・場所照合の結果。"""

    status: str  # "ok" | "mismatch" | "not_found" | "no_inventory"
    matched_locations: tuple[str, ...]
    matched_lot: str
    message: str

    @property
    def inventory_location_text(self) -> str:
        return ", ".join(self.matched_locations)


def normalize_cell_value(value: object) -> str:
    """Excelセル値を正規化文字列へ変換する（浮動小数の .0 除去・全角半角統一）。"""
    if value is None:
        return ""
    if isinstance(value, float):
        text = str(int(value)) if value.is_integer() else str(value)
    else:
        text = str(value)
        # XML経由で "20261208.0" のように文字列化された整数小数を補正
        if re.fullmatch(r"\d+\.0+", text.strip()):
            text = text.strip().split(".", 1)[0]
    return unicodedata.normalize("NFKC", text).strip()


def _is_header_row(loc: str, lot: str) -> bool:
    loc_low = loc.lower()
    lot_low = lot.lower()
    return loc_low in _HEADER_KEYWORDS or lot_low in _HEADER_KEYWORDS


class InventoryMaster:
    """
    在庫ファイルから読み込んだ場所(G列)・ロット(H列)を保持し、
    ロケーション一覧取得およびロット照合を提供するクラス。
    """

    def __init__(self, pairs: Iterable[tuple[object, object]] = (), source_path: Path | None = None) -> None:
        self.source_path = source_path
        self.loaded = False
        self._locations_order: list[str] = []
        self._locations_seen: set[str] = set()
        self._lot_to_locations: dict[str, list[str]] = {}
        self._row_count = 0

        for raw_loc, raw_lot in pairs:
            loc = normalize_cell_value(raw_loc)
            lot = normalize_cell_value(raw_lot)
            if not loc and not lot:
                continue
            if self._row_count == 0 and _is_header_row(loc, lot):
                continue
            self._row_count += 1

            if loc and loc not in self._locations_seen:
                self._locations_seen.add(loc)
                self._locations_order.append(loc)

            if lot:
                lot_key = lot.upper()
                loc_list = self._lot_to_locations.setdefault(lot_key, [])
                if loc and loc not in loc_list:
                    loc_list.append(loc)

        # 長いロットから優先して前方一致判定できるよう長さ降順でキャッシュ
        self._prefix_candidates: list[str] = sorted(
            (k for k in self._lot_to_locations if len(k) >= MIN_PREFIX_LEN),
            key=len,
            reverse=True,
        )
        if self._row_count > 0:
            self.loaded = True

    @property
    def locations(self) -> list[str]:
        return sort_names_ascending(self._locations_order)

    @property
    def row_count(self) -> int:
        return self._row_count

    @property
    def lot_count(self) -> int:
        return len(self._lot_to_locations)

    def match_scan(self, scanned_barcode: str, selected_location: str) -> InventoryMatchResult:
        """
        スキャンしたバーコードと選択ロケーションを在庫マスタと照合する。
        - 完全一致、または在庫側ロットが8桁以上で scanned_barcode.startswith(inv_lot) の場合にロット一致とみなす。
        """
        if not self.loaded:
            return InventoryMatchResult(
                status="no_inventory",
                matched_locations=(),
                matched_lot="",
                message="在庫ファイル未読込",
            )

        code_key = normalize_cell_value(scanned_barcode).upper()
        sel_loc = normalize_cell_value(selected_location)

        matched_lot = ""
        matched_locs: list[str] = []

        if code_key in self._lot_to_locations:
            matched_lot = code_key
            matched_locs = self._lot_to_locations[code_key]
        else:
            for inv_lot in self._prefix_candidates:
                if code_key.startswith(inv_lot):
                    matched_lot = inv_lot
                    matched_locs = self._lot_to_locations[inv_lot]
                    break

        if not matched_lot:
            return InventoryMatchResult(
                status="not_found",
                matched_locations=(),
                matched_lot="",
                message=f"在庫データに一致ロットなし ({scanned_barcode})",
            )

        locs_tuple = tuple(matched_locs)
        sel_loc_upper = sel_loc.upper()
        if any(loc.upper() == sel_loc_upper for loc in matched_locs):
            return InventoryMatchResult(
                status="ok",
                matched_locations=locs_tuple,
                matched_lot=matched_lot,
                message="OK",
            )

        inv_loc_str = ", ".join(matched_locs) if matched_locs else "(場所空欄)"
        return InventoryMatchResult(
            status="mismatch",
            matched_locations=locs_tuple,
            matched_lot=matched_lot,
            message=f"場所不一致: 選択[{sel_loc}] / 在庫[{inv_loc_str}]",
        )


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _extract_text_excluding_phonetic(elem: ET.Element) -> str:
    """<rPh>（フリガナ）を除外してセル/共有文字列のテキストを連結する。"""
    parts: list[str] = []
    for child in elem:
        name = _local_tag(child.tag)
        if name == "t" and child.text:
            parts.append(child.text)
        elif name == "r":
            for sub in child:
                if _local_tag(sub.tag) == "t" and sub.text:
                    parts.append(sub.text)
    return "".join(parts)


def _resolve_first_sheet_path(zf: zipfile.ZipFile) -> str:
    """workbook.xml と rels から1枚目シートのZIP内パスを解決する。"""
    default_path = "xl/worksheets/sheet1.xml"
    names = set(zf.namelist())
    if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
        return default_path

    try:
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        first_rid = ""
        for elem in wb_root.iter():
            if _local_tag(elem.tag) == "sheet":
                for k, v in elem.attrib.items():
                    if k.endswith("}id") or k == "r:id":
                        first_rid = v
                        break
                if first_rid:
                    break
        if not first_rid:
            return default_path

        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for elem in rels_root.iter():
            if _local_tag(elem.tag) == "Relationship" and elem.attrib.get("Id") == first_rid:
                target = elem.attrib.get("Target", "").lstrip("/")
                if not target.startswith("xl/"):
                    target = f"xl/{target}"
                if target in names:
                    return target
    except ET.ParseError:
        pass
    return default_path


def _read_pairs_via_xlsx(xlsx_path: Path) -> list[tuple[str, str]]:
    """標準ライブラリのみで .xlsx の1枚目シートから G列・H列を抽出する。"""
    with zipfile.ZipFile(xlsx_path, "r") as zf:
        names = set(zf.namelist())
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root:
                if _local_tag(si.tag) == "si":
                    shared_strings.append(_extract_text_excluding_phonetic(si))

        sheet_path = _resolve_first_sheet_path(zf)
        if sheet_path not in names:
            return []

        sheet_root = ET.fromstring(zf.read(sheet_path))
        pairs: list[tuple[str, str]] = []

        for row_elem in sheet_root.iter():
            if _local_tag(row_elem.tag) != "row":
                continue
            g_val = ""
            h_val = ""
            for cell in row_elem:
                if _local_tag(cell.tag) != "c":
                    continue
                ref = cell.attrib.get("r", "")
                match = _CELL_COL_PATTERN.match(ref)
                if not match:
                    continue
                col_letters = match.group(1).upper()
                if col_letters not in ("G", "H"):
                    continue

                cell_type = cell.attrib.get("t", "")
                value = ""
                if cell_type == "inlineStr":
                    for sub in cell:
                        if _local_tag(sub.tag) == "is":
                            value = _extract_text_excluding_phonetic(sub)
                            break
                else:
                    raw_v = ""
                    for sub in cell:
                        if _local_tag(sub.tag) == "v" and sub.text is not None:
                            raw_v = sub.text
                            break
                    if cell_type == "s" and raw_v.isdigit():
                        idx = int(raw_v)
                        if 0 <= idx < len(shared_strings):
                            value = shared_strings[idx]
                    else:
                        value = raw_v

                if col_letters == "G":
                    g_val = value
                else:
                    h_val = value

            if g_val or h_val:
                pairs.append((g_val, h_val))

        return pairs


def _read_pairs_via_xlrd(xls_path: Path) -> list[tuple[object, object]]:
    book = xlrd.open_workbook(str(xls_path), on_demand=True)
    try:
        sheet = book.sheet_by_index(0)
        if sheet.ncols <= COL_LOT_IDX:
            return []
        pairs: list[tuple[object, object]] = []
        for row_idx in range(sheet.nrows):
            loc_val = sheet.cell_value(row_idx, COL_LOCATION_IDX)
            lot_val = sheet.cell_value(row_idx, COL_LOT_IDX)
            pairs.append((loc_val, lot_val))
        return pairs
    finally:
        book.release_resources()


def _read_pairs_via_delimited_text(file_path: Path) -> list[tuple[str, str]]:
    """基幹システム出力のタブ区切り/カンマ区切りテキストをフォールバック読込する。"""
    raw_bytes = file_path.read_bytes()
    text = ""
    for enc in ("utf-8-sig", "cp932", "utf-16"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        return []

    delimiter = "\t" if "\t" in text[:2048] else ","
    reader = csv.reader(text.splitlines(), delimiter=delimiter)
    pairs: list[tuple[str, str]] = []
    for row in reader:
        if len(row) <= COL_LOT_IDX:
            continue
        pairs.append((row[COL_LOCATION_IDX], row[COL_LOT_IDX]))
    return pairs


def load_inventory_file(file_path: Path) -> tuple[InventoryMaster, str]:
    """
    指定パスの 在庫.xlsx / 在庫.xls から G列(場所)・H列(ロット) を読み込む。
    先頭マジックバイトで形式を自動判別する。
    """
    if not file_path.exists():
        return InventoryMaster(source_path=file_path), f"{file_path.name} が見つかりません"

    try:
        with file_path.open("rb") as f:
            magic = f.read(4)
    except OSError as exc:
        return InventoryMaster(source_path=file_path), f"{file_path.name} を開けません: {exc}"

    pairs: list[tuple[object, object]] = []
    try:
        if magic == b"PK\x03\x04":
            pairs = list(_read_pairs_via_xlsx(file_path))
        elif magic == b"\xd0\xcf\x11\xe0":
            pairs = _read_pairs_via_xlrd(file_path)
        else:
            pairs = list(_read_pairs_via_delimited_text(file_path))
    except Exception as exc:
        return InventoryMaster(source_path=file_path), f"{file_path.name} の読込失敗: {exc}"

    master = InventoryMaster(pairs=pairs, source_path=file_path)
    if not master.loaded:
        return master, f"{file_path.name} に有効なG列・H列データがありません"

    return master, f"{file_path.name} 読込済 (場所 {len(master.locations)}件 / ロット {master.lot_count}件)"


def load_inventory_from_dir(base_dir: Path) -> tuple[InventoryMaster, str]:
    """
    フォルダ内の 在庫.xlsx / 在庫.xls を自動検出して読み込む。
    両方存在する場合は更新日時が新しい方を優先する。
    """
    existing = [base_dir / name for name in INVENTORY_FILENAMES if (base_dir / name).exists()]
    if not existing:
        return InventoryMaster(), "在庫.xlsx / 在庫.xls 未配置"

    target = max(existing, key=lambda p: p.stat().st_mtime)
    return load_inventory_file(target)


# 後方互換エイリアス
load_inventory_xls = load_inventory_file
