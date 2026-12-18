"""
BarcodeScannerApp ユニットテスト。
"""

from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from inventory_loader import (
    InventoryMaster,
    build_location_tree,
    load_inventory_from_dir,
    load_inventory_xls,
    sort_names_ascending,
)
from scanner_detector import ScanInputClassifier, find_connected_scanners, parse_vid_pid
from storage_and_sync import (
    AppConfig,
    BrowserGasSender,
    ScanRecord,
    ScanStore,
    build_auto_post_html,
    load_config,
    normalize_barcode,
    save_config,
    send_records_to_gas,
)


class TestScannerDetector(unittest.TestCase):
    def test_parse_vid_pid(self) -> None:
        path = r"\\?\HID#VID_0C2E&PID_1181&MI_00#7&18ba2e16&0&0000#{884b96c3-56ef-11d1-bc8c-00a0c91405dd}"
        self.assertEqual(parse_vid_pid(path), ("0C2E", "1181"))
        self.assertIsNone(parse_vid_pid(r"\\?\ACPI#HPQ8002#4&1b675235&0#"))

    def test_find_connected_scanners_exact_and_auto(self) -> None:
        mock_paths = [
            r"\\?\HID#VID_0C2E&PID_1181&MI_00#7&18ba2e16&0&0000#{884b96c3}",
            r"\\?\HID#VID_045E&PID_07A6&MI_00#7&24c9fc82&0&0000#{884b96c3}",
        ]
        found_exact = find_connected_scanners("0C2E", "1181", device_paths=mock_paths)
        self.assertEqual(len(found_exact), 1)
        self.assertEqual(found_exact[0].vid, "0C2E")
        self.assertEqual(found_exact[0].pid, "1181")

        found_auto = find_connected_scanners("", "", device_paths=mock_paths)
        self.assertEqual(len(found_auto), 1)
        self.assertEqual(found_auto[0].vendor_name, "Honeywell / Metrologic")

        found_missing = find_connected_scanners("9999", "0001", device_paths=mock_paths)
        self.assertEqual(found_missing, [])

    def test_scan_input_classifier(self) -> None:
        clf = ScanInputClassifier()

        # スキャナー想定: 10文字を15ms間隔で高速連続入力 -> True
        t = 100.0
        for _ in range(10):
            clf.record_char(now=t)
            t += 0.015
        self.assertTrue(clf.is_scanner_input("LOT1234567"))

        # 手入力想定: 150ms間隔で入力 -> False
        clf.reset()
        t = 200.0
        for _ in range(10):
            clf.record_char(now=t)
            t += 0.150
        self.assertFalse(clf.is_scanner_input("LOT1234567"))

        # 高速入力でも途中でBackSpace等の編集キーが入れば手入力 -> False
        clf.reset()
        t = 300.0
        for _ in range(6):
            clf.record_char(now=t)
            t += 0.010
        clf.mark_manual_edit()
        self.assertFalse(clf.is_scanner_input("LOT123"))

        # 3文字以下の短文はスキャナー判定しない -> False
        clf.reset()
        t = 400.0
        for _ in range(3):
            clf.record_char(now=t)
            t += 0.010
        self.assertFalse(clf.is_scanner_input("ABC"))


class TestStorageAndSync(unittest.TestCase):
    def test_normalize_and_unique_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            pending = tmp_dir / "pending.json"
            history = tmp_dir / "history.csv"
            store = ScanStore(pending, history)

            ok1, rec1, _ = store.add_scan(
                "  ００１２３ＡＢＣ  ",
                "田中",
                "倉庫A",
                inventory_location="倉庫A",
                memo="検品OK",
                scanned_at="2026-12-07 12:00:00",
            )
            self.assertTrue(ok1)
            self.assertIsNotNone(rec1)
            assert rec1 is not None
            self.assertEqual(rec1.barcode, "00123ABC")
            self.assertEqual(rec1.inventory_location, "倉庫A")
            self.assertEqual(rec1.memo, "検品OK")

            # 同一コード（半角）は重複スキップされること
            ok2, rec2, msg2 = store.add_scan("00123ABC", "佐藤", "倉庫B", scanned_at="2026-12-07 12:01:00")
            self.assertFalse(ok2)
            self.assertIsNone(rec2)
            self.assertIn("重複", msg2)
            self.assertEqual(len(store), 1)

            # 再起動を想定した再読込でもユニーク状態とメモ・在庫場所が復元されること
            store_reloaded = ScanStore(pending, history)
            self.assertEqual(len(store_reloaded), 1)
            self.assertEqual(store_reloaded.records[0].barcode, "00123ABC")
            self.assertEqual(store_reloaded.records[0].inventory_location, "倉庫A")
            self.assertEqual(store_reloaded.records[0].memo, "検品OK")

            # 履歴CSV出力（UTF-8 BOM付 / 7列）
            store_reloaded.append_history_csv(store_reloaded.records, "2026-12-07 12:05:00")
            with history.open("r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))
            self.assertEqual(len(rows), 2)
            self.assertEqual(len(rows[0]), 7)
            self.assertEqual(rows[1][1], "00123ABC")
            self.assertEqual(rows[1][2], "田中")
            self.assertEqual(rows[1][3], "倉庫A")
            self.assertEqual(rows[1][4], "倉庫A")
            self.assertEqual(rows[1][5], "検品OK")

    def test_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = AppConfig(
                gas_url="https://script.google.com/macros/s/test/exec",
                operators=["山田", "鈴木"],
                locations=["棚1", "棚2"],
            )
            save_config(cfg_path, cfg)
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.gas_url, cfg.gas_url)
            self.assertEqual(loaded.operators, ["山田", "鈴木"])
            self.assertEqual(loaded.locations, ["棚1", "棚2"])

    def test_send_records_to_gas_success_and_error(self) -> None:
        records = [
            ScanRecord("2026-12-07 12:00:00", "00123ABC", "田中", "倉庫A"),
        ]

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"status": "ok", "inserted": 1}

        with patch("storage_and_sync.requests.post", return_value=mock_resp) as mock_post:
            ok, msg = send_records_to_gas("https://script.google.com/macros/s/demo/exec", records)
            self.assertTrue(ok)
            self.assertIn("1 件", msg)
            mock_post.assert_called_once()
            sent_payload = mock_post.call_args.kwargs["json"]
            self.assertEqual(sent_payload["records"][0]["barcode"], "00123ABC")

        # URL未設定
        ok_empty, msg_empty = send_records_to_gas("", records)
        self.assertFalse(ok_empty)
        self.assertIn("設定されていません", msg_empty)

    def test_browser_gas_sender_flow(self) -> None:
        import urllib.error
        import urllib.request

        records = [
            ScanRecord("2026-12-07 12:00:00", "00123ABC", '田中"太郎', "倉庫A"),
        ]
        html_doc = build_auto_post_html(
            "https://script.google.com/macros/s/demo/exec",
            '{"records":[{"barcode":"00123ABC"}]}',
            "http://127.0.0.1:9999/callback?token=abc",
        )
        self.assertIn('method="POST"', html_doc)
        self.assertIn('name="payload"', html_doc)

        sender = BrowserGasSender()
        callback_results: list[tuple[bool, str]] = []
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            started, _ = sender.start(
                gas_url="https://script.google.com/macros/s/demo/exec",
                records=records,
                on_callback=lambda ok, msg: callback_results.append((ok, msg)),
                open_browser=False,
            )
            self.assertTrue(started)

            # /send が自動POST用HTMLを返すこと
            with opener.open(sender.send_url, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = resp.read().decode("utf-8")
                self.assertIn("00123ABC", body)
                self.assertIn('getElementById("gasForm").submit()', body)

            # トークン不一致は403になること
            bad_url = sender.send_url.split("?")[0] + "?token=invalid"
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(bad_url, timeout=5)
            self.assertEqual(ctx.exception.code, 403)

            # /callback 受信で完了通知が発火すること
            cb_url = sender.callback_url + "&status=ok&inserted=1"
            with opener.open(cb_url, timeout=5) as cb_resp:
                self.assertEqual(cb_resp.status, 200)
                self.assertEqual(cb_resp.headers.get("Access-Control-Allow-Private-Network"), "true")

            result = sender.wait_for_callback(timeout_sec=2.0)
            self.assertIsNotNone(result)
            assert result is not None
            self.assertTrue(result[0])
            self.assertIn("1 件", result[1])
            self.assertEqual(callback_results, [result])
        finally:
            sender.close()


class TestInventoryLoader(unittest.TestCase):
    def test_match_startswith_8_digits_and_location(self) -> None:
        master = InventoryMaster(
            pairs=[
                ("場所", "ロット"),
                ("棚A-01", "LOT12345"),        # 8桁（省略あり想定）
                ("棚B-02", 20261208.0),        # Excel数値セル (.0 除去で8桁)
                ("棚C-03", "SHORT77"),         # 7桁（前方一致対象外）
                ("棚A-01", "EXACT999"),
            ]
        )
        self.assertTrue(master.loaded)
        self.assertEqual(master.locations, ["棚A-01", "棚B-02", "棚C-03"])

        # 8桁以上 startswith 一致 & 場所一致 -> OK
        r_ok = master.match_scan("LOT123459999", "棚A-01")
        self.assertEqual(r_ok.status, "ok")
        self.assertEqual(r_ok.inventory_location_text, "棚A-01")

        # 数値セル由来の8桁 startswith 一致 & 場所不一致 -> mismatch
        r_mis = master.match_scan("202612080001", "棚A-01")
        self.assertEqual(r_mis.status, "mismatch")
        self.assertEqual(r_mis.inventory_location_text, "棚B-02")

        # 7桁以下は startswith でヒットしないこと (完全一致のみ)
        r_short_prefix = master.match_scan("SHORT778899", "棚C-03")
        self.assertEqual(r_short_prefix.status, "not_found")
        r_short_exact = master.match_scan("SHORT77", "棚C-03")
        self.assertEqual(r_short_exact.status, "ok")

    def test_load_inventory_tsv_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            xls_path = Path(tmp) / "在庫.xls"
            # A〜H列の8列タブ区切りデータ（G列=場所, H列=ロット）
            lines = [
                "A\tB\tC\tD\tE\tF\t場所\tロット",
                "1\t2\t3\t4\t5\t6\tエリア1\tABCD1234",
                "1\t2\t3\t4\t5\t6\tエリア2\tEFGH5678",
            ]
            xls_path.write_text("\n".join(lines), encoding="cp932")

            master, msg = load_inventory_xls(xls_path)
            self.assertTrue(master.loaded)
            self.assertIn("場所 2件", msg)
            self.assertEqual(master.locations, ["エリア1", "エリア2"])
            self.assertEqual(master.match_scan("ABCD123499", "エリア1").status, "ok")
            self.assertEqual(master.match_scan("ABCD123499", "エリア2").status, "mismatch")

    def test_load_inventory_xlsx_and_auto_detect(self) -> None:
        import zipfile

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            xlsx_path = tmp_dir / "在庫.xlsx"

            shared_strings_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="4" uniqueCount="4">
  <si><t>場所</t><rPh sb="0" eb="2"><t>バショ</t></rPh></si>
  <si><t>ロット</t></si>
  <si><t>棚X-10</t></si>
  <si><t>LOT98765</t></si>
</sst>"""
            sheet1_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <sheetData>
    <row r="1">
      <c r="G1" t="s"><v>0</v></c>
      <c r="H1" t="s"><v>1</v></c>
    </row>
    <row r="2">
      <c r="G2" t="s"><v>2</v></c>
      <c r="H2" t="s"><v>3</v></c>
    </row>
    <row r="3">
      <c r="G3" t="inlineStr"><is><t>棚Y-20</t></is></c>
      <c r="H3"><v>20261208</v></c>
    </row>
  </sheetData>
</worksheet>"""
            workbook_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
          xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="在庫" sheetId="1" r:id="rId1"/>
  </sheets>
</workbook>"""
            rels_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>"""

            with zipfile.ZipFile(xlsx_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("xl/sharedStrings.xml", shared_strings_xml)
                zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)
                zf.writestr("xl/workbook.xml", workbook_xml)
                zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)

            master, msg = load_inventory_from_dir(tmp_dir)
            self.assertTrue(master.loaded)
            self.assertIn("在庫.xlsx", msg)
            self.assertEqual(master.locations, ["棚X-10", "棚Y-20"])
            self.assertEqual(master.match_scan("LOT98765001", "棚X-10").status, "ok")
            self.assertEqual(master.match_scan("20261208999", "棚Y-20").status, "ok")
            self.assertEqual(master.match_scan("20261208999", "棚X-10").status, "mismatch")

    def test_sort_and_build_location_tree(self) -> None:
        sorted_vals = sort_names_ascending(["B-2", "A-10", "A-2", "A-1", "検品エリア", "A-2"])
        self.assertEqual(sorted_vals, ["A-1", "A-2", "A-10", "B-2", "検品エリア"])

        tree = build_location_tree(
            [
                "10-01",
                "2-02",
                "2-01",
                "A1-02",
                "A1-01",
                "B2-05",
                "NE-01",
                "ne-02",
                "ne",
                "REWORK-02",
                "REWORK-01",
                "REWORK-A-01",
                "REWORK",
                "AA-01",
                "検品エリア",
            ]
        )
        top_labels = [n.label for n in tree]
        self.assertEqual(top_labels, ["DC", "NEION", "REWORK", "その他"])

        # 1. DC -> 2 -> [2-01, 2-02], 10 -> [10-01]
        num_children = tree[0].children
        assert num_children is not None
        self.assertEqual([c.label for c in num_children], ["2", "10"])
        assert num_children[0].children is not None
        self.assertEqual([c.full_value for c in num_children[0].children], ["2-01", "2-02"])

        # 2. NEION -> A1, B2, ne(直下), NE(NE-01, ne-02統合)
        a1_children = tree[1].children
        assert a1_children is not None
        self.assertEqual([c.label for c in a1_children], ["A1", "B2", "ne", "NE"])
        assert a1_children[0].children is not None
        self.assertEqual([c.full_value for c in a1_children[0].children], ["A1-01", "A1-02"])
        self.assertEqual(a1_children[2].full_value, "ne")
        assert a1_children[3].children is not None
        self.assertEqual([c.full_value for c in a1_children[3].children], ["NE-01", "ne-02"])

        # 3. REWORK -> 二重ネストせず直下に A(サブ), REWORK, REWORK-01, REWORK-02
        rw_children = tree[2].children
        assert rw_children is not None
        self.assertEqual([c.label for c in rw_children], ["A", "REWORK", "REWORK-01", "REWORK-02"])
        assert rw_children[0].children is not None
        self.assertEqual([c.full_value for c in rw_children[0].children], ["REWORK-A-01"])

        # 4. その他 -> AA -> [AA-01], 検品エリア
        other_children = tree[3].children
        assert other_children is not None
        self.assertEqual([c.label for c in other_children], ["AA", "検品エリア"])
        assert other_children[0].children is not None
        self.assertEqual([c.full_value for c in other_children[0].children], ["AA-01"])
        self.assertEqual(other_children[1].full_value, "検品エリア")

    def test_send_batches_and_restore_from_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            pending = tmp_dir / "pending.json"
            history = tmp_dir / "history.csv"
            send_log = tmp_dir / "send_batches.json"
            store = ScanStore(pending, history, send_log)

            _, r1, _ = store.add_scan("ITEM-001", "佐藤", "倉庫A", scanned_at="2026-12-18 10:00:00")
            _, r2, _ = store.add_scan("ITEM-002", "佐藤", "倉庫A", scanned_at="2026-12-18 10:00:05")
            assert r1 is not None and r2 is not None
            snapshot = [r1, r2]

            # バックグラウンド送信中に新しいスキャンを追加
            store.add_scan("ITEM-003", "佐藤", "倉庫A", scanned_at="2026-12-18 10:00:10")

            # 送信完了時: スナップショット分のみ自動削除され、ITEM-003 は残る
            store.append_history_csv(snapshot, "2026-12-18 10:00:12")
            store.append_send_batch("success", "2件送信", snapshot, "2026-12-18 10:00:12")
            removed = store.remove_exact_records(snapshot)
            self.assertEqual(removed, 2)
            self.assertEqual([r.barcode for r in store.records], ["ITEM-003"])

            # 失敗バッチ記録
            store.append_send_batch("failed", "タイムアウト", [r1], "2026-12-18 10:01:00")
            batches = store.load_send_batches()
            self.assertEqual(len(batches), 2)
            self.assertEqual(batches[0].status, "failed")
            self.assertEqual(batches[1].status, "success")

            # 送信リストから復旧（ITEM-001, ITEM-002 が復旧、既に存在する ITEM-003 は重複スキップ）
            restored, skipped = store.restore_records(batches[1].records + store.records)
            self.assertEqual(restored, 2)
            self.assertEqual(skipped, 1)
            self.assertEqual(
                {r.barcode for r in store.records},
                {"ITEM-001", "ITEM-002", "ITEM-003"},
            )


if __name__ == "__main__":
    unittest.main()
