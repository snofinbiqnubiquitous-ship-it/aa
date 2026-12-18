"""
バーコードスキャナー検知・ユニーク記録・GAS一括送信 デスクトップアプリ (.pyw)
"""

from __future__ import annotations

import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk
import winsound

import customtkinter as ctk

from inventory_loader import (
    InventoryMaster,
    LocationMenuNode,
    build_location_tree,
    load_inventory_from_dir,
    sort_names_ascending,
)
from scanner_detector import ScanInputClassifier, find_connected_scanners
from storage_and_sync import (
    AppConfig,
    BrowserGasSender,
    ScanRecord,
    ScanStore,
    SendBatchRecord,
    load_config,
    normalize_barcode,
    save_config,
)

BASE_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
PENDING_PATH = BASE_DIR / "pending_scans.json"
HISTORY_CSV_PATH = BASE_DIR / "sent_history.csv"
SEND_LOG_PATH = BASE_DIR / "send_batches.json"

POLL_INTERVAL_MS = 1500
AUTO_SUBMIT_DELAY_MS = 200


def _play_beep(kind: str) -> None:
    """登録成功・一致OK・重複警告・不一致アラートの効果音を非同期で鳴らす。"""
    def _worker() -> None:
        try:
            if kind == "ok":
                # 一致OK: ド (C6) の1音のみ
                winsound.Beep(1047, 80)
            elif kind == "plain_ok":
                # 通常登録（在庫未読込時）: 短い単音
                winsound.Beep(1200, 65)
            elif kind == "dup":
                # 重複スキップ: 低い単音
                winsound.Beep(450, 180)
            elif kind == "alert":
                # 不一致・未登録アラート: 下降2音警告音
                winsound.Beep(1800, 150)
                winsound.Beep(1100, 220)
            elif kind == "sent":
                winsound.MessageBeep(winsound.MB_OK)
        except RuntimeError:
            pass

    threading.Thread(target=_worker, daemon=True).start()


class SettingsDialog(ctk.CTkToplevel):
    """GAS URL・担当者・ロケーション・スキャナーVID/PIDを編集する設定ダイアログ。"""

    def __init__(self, master: BarcodeScannerApp, cfg: AppConfig) -> None:
        super().__init__(master)
        self.app = master
        self.cfg = cfg

        self.title("アプリ設定")
        self.geometry("560x540")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        self.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(self, text="GAS WebアプリURL", anchor="w", font=("Yu Gothic UI", 13, "bold")).grid(
            row=0, column=0, padx=16, pady=(14, 4), sticky="ew"
        )
        self.url_entry = ctk.CTkEntry(self, placeholder_text="https://script.google.com/macros/s/.../exec")
        self.url_entry.grid(row=1, column=0, padx=16, pady=(0, 10), sticky="ew")
        self.url_entry.insert(0, cfg.gas_url)

        # スキャナーVID/PID
        vid_frame = ctk.CTkFrame(self, fg_color="transparent")
        vid_frame.grid(row=2, column=0, padx=16, pady=(0, 10), sticky="ew")
        vid_frame.grid_columnconfigure((1, 3), weight=1)

        ctk.CTkLabel(vid_frame, text="スキャナー VID:").grid(row=0, column=0, padx=(0, 6))
        self.vid_entry = ctk.CTkEntry(vid_frame, width=100, placeholder_text="0C2E")
        self.vid_entry.grid(row=0, column=1, padx=(0, 16), sticky="w")
        self.vid_entry.insert(0, cfg.scanner_vid)

        ctk.CTkLabel(vid_frame, text="PID (任意):").grid(row=0, column=2, padx=(0, 6))
        self.pid_entry = ctk.CTkEntry(vid_frame, width=100, placeholder_text="1181")
        self.pid_entry.grid(row=0, column=3, sticky="w")
        self.pid_entry.insert(0, cfg.scanner_pid)

        # 担当者・ロケーションを横並び編集
        lists_frame = ctk.CTkFrame(self, fg_color="transparent")
        lists_frame.grid(row=3, column=0, padx=16, pady=(0, 12), sticky="nsew")
        lists_frame.grid_columnconfigure((0, 1), weight=1)
        self.grid_rowconfigure(3, weight=1)

        ctk.CTkLabel(lists_frame, text="担当者リスト（1行1名）", anchor="w", font=("Yu Gothic UI", 13, "bold")).grid(
            row=0, column=0, padx=(0, 8), pady=(0, 4), sticky="ew"
        )
        ctk.CTkLabel(lists_frame, text="ロケーションリスト（1行1箇所）", anchor="w", font=("Yu Gothic UI", 13, "bold")).grid(
            row=0, column=1, padx=(8, 0), pady=(0, 4), sticky="ew"
        )

        self.operators_box = ctk.CTkTextbox(lists_frame, height=220)
        self.operators_box.grid(row=1, column=0, padx=(0, 8), sticky="nsew")
        self.operators_box.insert("1.0", "\n".join(cfg.operators or []))

        self.locations_box = ctk.CTkTextbox(lists_frame, height=220)
        self.locations_box.grid(row=1, column=1, padx=(8, 0), sticky="nsew")
        self.locations_box.insert("1.0", "\n".join(cfg.locations or []))

        # ボタン行
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.grid(row=4, column=0, padx=16, pady=(0, 14), sticky="e")

        ctk.CTkButton(btn_frame, text="キャンセル", width=100, fg_color="#64748B", command=self.destroy).pack(
            side="left", padx=(0, 8)
        )
        ctk.CTkButton(btn_frame, text="保存", width=100, command=self._on_save).pack(side="left")

    def _on_save(self) -> None:
        operators = [
            line.strip()
            for line in self.operators_box.get("1.0", "end").splitlines()
            if line.strip()
        ]
        locations = [
            line.strip()
            for line in self.locations_box.get("1.0", "end").splitlines()
            if line.strip()
        ]
        if not operators:
            messagebox.showwarning("入力エラー", "担当者を1名以上入力してください。", parent=self)
            return
        if not locations:
            messagebox.showwarning("入力エラー", "ロケーションを1件以上入力してください。", parent=self)
            return

        self.cfg.gas_url = self.url_entry.get().strip()
        self.cfg.scanner_vid = self.vid_entry.get().strip().upper()
        self.cfg.scanner_pid = self.pid_entry.get().strip().upper()
        self.cfg.operators = operators
        self.cfg.locations = locations
        if self.cfg.last_operator not in operators:
            self.cfg.last_operator = operators[0]
        if self.cfg.last_location not in locations:
            self.cfg.last_location = locations[0]

        save_config(CONFIG_PATH, self.cfg)
        self.app.apply_config_changes()
        self.destroy()


class SendHistoryRestoreDialog(ctk.CTkToplevel):
    """送信履歴（成功・失敗・中止）から未送信リストへデータを復旧するダイアログ。"""

    STATUS_LABELS = {
        "success": "成功",
        "failed": "失敗",
        "cancelled": "中止",
    }

    def __init__(self, parent: BarcodeScannerApp, batches: list[SendBatchRecord]) -> None:
        super().__init__(parent)
        self.app = parent
        self.batches = batches
        self.title("送信リストから復旧")
        self.geometry("760x520")
        self.minsize(640, 420)
        self.transient(parent)
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", self._close)

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)
        self.grid_rowconfigure(3, weight=2)

        ctk.CTkLabel(
            self,
            text="送信履歴バッチ一覧（失敗・再送したい送信分を選択して復旧できます）",
            anchor="w",
            font=("Yu Gothic UI", 13, "bold"),
        ).grid(row=0, column=0, padx=16, pady=(12, 4), sticky="ew")

        batch_frame = ctk.CTkFrame(self, corner_radius=6)
        batch_frame.grid(row=1, column=0, padx=16, pady=(0, 8), sticky="nsew")
        batch_frame.grid_columnconfigure(0, weight=1)
        batch_frame.grid_rowconfigure(0, weight=1)

        self.batch_tree = ttk.Treeview(
            batch_frame,
            columns=("attempted_at", "status", "count", "message"),
            show="headings",
            style="Scan.Treeview",
            selectmode="browse",
        )
        self.batch_tree.heading("attempted_at", text="送信日時")
        self.batch_tree.heading("status", text="状態")
        self.batch_tree.heading("count", text="件数")
        self.batch_tree.heading("message", text="結果メッセージ")
        self.batch_tree.column("attempted_at", width=150, anchor="center", stretch=False)
        self.batch_tree.column("status", width=64, anchor="center", stretch=False)
        self.batch_tree.column("count", width=60, anchor="center", stretch=False)
        self.batch_tree.column("message", width=360, anchor="w", stretch=True)

        batch_scroll = ttk.Scrollbar(batch_frame, orient="vertical", command=self.batch_tree.yview)
        self.batch_tree.configure(yscrollcommand=batch_scroll.set)
        self.batch_tree.grid(row=0, column=0, padx=(8, 0), pady=8, sticky="nsew")
        batch_scroll.grid(row=0, column=1, padx=(0, 8), pady=8, sticky="ns")
        self.batch_tree.bind("<<TreeviewSelect>>", self._on_batch_select)

        ctk.CTkLabel(
            self,
            text="選択した送信分の詳細データ",
            anchor="w",
            font=("Yu Gothic UI", 12, "bold"),
        ).grid(row=2, column=0, padx=16, pady=(4, 4), sticky="ew")

        detail_frame = ctk.CTkFrame(self, corner_radius=6)
        detail_frame.grid(row=3, column=0, padx=16, pady=(0, 10), sticky="nsew")
        detail_frame.grid_columnconfigure(0, weight=1)
        detail_frame.grid_rowconfigure(0, weight=1)

        self.detail_tree = ttk.Treeview(
            detail_frame,
            columns=("scanned_at", "barcode", "operator", "location", "inventory_location", "memo"),
            show="headings",
            style="Scan.Treeview",
            selectmode="extended",
        )
        self.detail_tree.heading("scanned_at", text="読み取り日時")
        self.detail_tree.heading("barcode", text="バーコード")
        self.detail_tree.heading("operator", text="担当者")
        self.detail_tree.heading("location", text="ロケーション")
        self.detail_tree.heading("inventory_location", text="在庫場所(G列)")
        self.detail_tree.heading("memo", text="メモ")
        self.detail_tree.column("scanned_at", width=130, anchor="center", stretch=False)
        self.detail_tree.column("barcode", width=140, anchor="w", stretch=True)
        self.detail_tree.column("operator", width=78, anchor="w", stretch=False)
        self.detail_tree.column("location", width=90, anchor="w", stretch=False)
        self.detail_tree.column("inventory_location", width=95, anchor="w", stretch=False)
        self.detail_tree.column("memo", width=120, anchor="w", stretch=True)

        detail_scroll = ttk.Scrollbar(detail_frame, orient="vertical", command=self.detail_tree.yview)
        self.detail_tree.configure(yscrollcommand=detail_scroll.set)
        self.detail_tree.grid(row=0, column=0, padx=(8, 0), pady=8, sticky="nsew")
        detail_scroll.grid(row=0, column=1, padx=(0, 8), pady=8, sticky="ns")

        btn_row = ctk.CTkFrame(self, fg_color="transparent")
        btn_row.grid(row=4, column=0, padx=16, pady=(0, 14), sticky="ew")

        ctk.CTkButton(
            btn_row,
            text="閉じる",
            width=96,
            fg_color="#64748B",
            hover_color="#475569",
            command=self._close,
        ).pack(side="left")

        ctk.CTkButton(
            btn_row,
            text="選択行のみ復旧",
            width=140,
            fg_color="#0284C7",
            hover_color="#0369A1",
            command=self._restore_selected_rows,
        ).pack(side="right", padx=(8, 0))

        ctk.CTkButton(
            btn_row,
            text="この送信分をすべて復旧",
            width=180,
            fg_color="#16A34A",
            hover_color="#15803D",
            command=self._restore_entire_batch,
        ).pack(side="right")

        for idx, b in enumerate(self.batches):
            st_text = self.STATUS_LABELS.get(b.status, b.status)
            self.batch_tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(b.attempted_at, st_text, f"{len(b.records)}件", b.message),
            )

        if self.batches:
            self.batch_tree.selection_set("0")
            self._populate_detail(self.batches[0])

    def _get_selected_batch(self) -> SendBatchRecord | None:
        sel = self.batch_tree.selection()
        if not sel:
            return None
        try:
            idx = int(sel[0])
            return self.batches[idx]
        except (ValueError, IndexError):
            return None

    def _on_batch_select(self, _event: object = None) -> None:
        batch = self._get_selected_batch()
        if batch is not None:
            self._populate_detail(batch)

    def _populate_detail(self, batch: SendBatchRecord) -> None:
        self.detail_tree.delete(*self.detail_tree.get_children())
        for idx, rec in enumerate(batch.records):
            self.detail_tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(
                    rec.scanned_at,
                    rec.barcode,
                    rec.operator,
                    rec.location,
                    rec.inventory_location,
                    rec.memo,
                ),
            )

    def _restore_entire_batch(self) -> None:
        batch = self._get_selected_batch()
        if batch is None:
            return
        self.app.restore_from_history(batch.records)
        self._close()

    def _restore_selected_rows(self) -> None:
        batch = self._get_selected_batch()
        if batch is None:
            return
        sel = self.detail_tree.selection()
        if not sel:
            return
        selected_records: list[ScanRecord] = []
        for item_id in sel:
            try:
                selected_records.append(batch.records[int(item_id)])
            except (ValueError, IndexError):
                continue
        if selected_records:
            self.app.restore_from_history(selected_records)
            self._close()

    def _close(self) -> None:
        self.destroy()
        self.app._focus_scan_entry()


class BarcodeScannerApp(ctk.CTk):
    """メインウィンドウ。"""

    def __init__(self) -> None:
        super().__init__()
        ctk.set_appearance_mode("System")
        ctk.set_default_color_theme("blue")

        self.title("バーコードスキャン & GAS一括送信")
        self.geometry("760x620")
        self.minsize(660, 480)

        self.cfg = load_config(CONFIG_PATH)
        self.store = ScanStore(PENDING_PATH, HISTORY_CSV_PATH, SEND_LOG_PATH)
        self.inventory: InventoryMaster
        self.inventory, self._inventory_status = load_inventory_from_dir(BASE_DIR)
        self.browser_sender = BrowserGasSender()
        self.input_classifier = ScanInputClassifier()
        self._is_sending = False
        self._auto_submit_after_id: str | None = None
        self._sending_records: list[ScanRecord] = []
        self._current_locations: list[str] = sort_names_ascending(self.cfg.locations or ["倉庫A"])
        self._location_menu: tk.Menu | None = None

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build_ui()
        self._apply_inventory_locations()
        self._refresh_table()
        self._poll_scanner_status()
        self.after(200, self._focus_scan_entry)

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)

        # 1. ヘッダー（スキャナー接続状態 + 在庫状態 + 設定ボタン）
        header = ctk.CTkFrame(self, corner_radius=8)
        header.grid(row=0, column=0, padx=12, pady=(12, 6), sticky="ew")
        header.grid_columnconfigure(1, weight=1)

        self.status_dot = ctk.CTkLabel(
            header,
            text="●",
            font=("Yu Gothic UI", 16, "bold"),
            text_color="#DC2626",
            width=20,
        )
        self.status_dot.grid(row=0, column=0, padx=(10, 4), pady=(8, 2))

        self.scanner_label = ctk.CTkLabel(
            header,
            text="スキャナー確認中...",
            font=("Yu Gothic UI", 13, "bold"),
            anchor="w",
        )
        self.scanner_label.grid(row=0, column=1, padx=4, pady=(8, 2), sticky="ew")

        self.reload_inv_btn = ctk.CTkButton(
            header,
            text="在庫再読込",
            width=84,
            height=28,
            fg_color="#0284C7",
            hover_color="#0369A1",
            command=self._reload_inventory,
        )
        self.reload_inv_btn.grid(row=0, column=2, rowspan=2, padx=(6, 6), pady=8)

        self.settings_btn = ctk.CTkButton(
            header,
            text="設定",
            width=64,
            height=28,
            fg_color="#475569",
            hover_color="#334155",
            command=self._open_settings,
        )
        self.settings_btn.grid(row=0, column=3, rowspan=2, padx=(0, 10), pady=8)

        self.inventory_label = ctk.CTkLabel(
            header,
            text=self._inventory_status,
            font=("Yu Gothic UI", 11),
            text_color="#475569",
            anchor="w",
        )
        self.inventory_label.grid(row=1, column=1, padx=4, pady=(0, 8), sticky="ew")

        # 2. 担当者・ロケーション選択行
        select_frame = ctk.CTkFrame(self, corner_radius=8)
        select_frame.grid(row=1, column=0, padx=16, pady=6, sticky="ew")
        select_frame.grid_columnconfigure((1, 3), weight=1)

        ctk.CTkLabel(select_frame, text="担当者", font=("Yu Gothic UI", 13, "bold")).grid(
            row=0, column=0, padx=(14, 8), pady=12
        )
        sorted_operators = sort_names_ascending(self.cfg.operators or ["TEAM A"])
        if self.cfg.last_operator not in sorted_operators:
            self.cfg.last_operator = sorted_operators[0]
        self.operator_var = tk.StringVar(value=self.cfg.last_operator)
        self.operator_menu = ctk.CTkOptionMenu(
            select_frame,
            values=sorted_operators,
            variable=self.operator_var,
            command=self._on_selector_changed,
            font=("Yu Gothic UI", 13),
        )
        self.operator_menu.grid(row=0, column=1, padx=(0, 20), pady=12, sticky="ew")

        ctk.CTkLabel(select_frame, text="ロケーション", font=("Yu Gothic UI", 13, "bold")).grid(
            row=0, column=2, padx=(0, 8), pady=12
        )
        if self.cfg.last_location not in self._current_locations:
            self.cfg.last_location = self._current_locations[0]
        self.location_var = tk.StringVar(value=self.cfg.last_location)
        self.location_btn = ctk.CTkButton(
            select_frame,
            text=f"{self.cfg.last_location}  ▼",
            anchor="w",
            font=("Yu Gothic UI", 13),
            command=self._show_location_menu,
        )
        self.location_btn.grid(row=0, column=3, padx=(0, 14), pady=12, sticky="ew")
        self._rebuild_location_menu(self._current_locations)

        # 3. バーコード入力 & メモ入力エリア
        scan_frame = ctk.CTkFrame(self, corner_radius=8)
        scan_frame.grid(row=2, column=0, padx=16, pady=6, sticky="ew")
        scan_frame.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(scan_frame, text="バーコード読取", font=("Yu Gothic UI", 13, "bold")).grid(
            row=0, column=0, padx=(14, 10), pady=(12, 6), sticky="w"
        )
        self.scan_entry = ctk.CTkEntry(
            scan_frame,
            placeholder_text="スキャンで自動登録 / 手入力は「手動登録」ボタンで登録",
            font=("Consolas", 15),
            height=38,
        )
        self.scan_entry.grid(row=0, column=1, padx=(0, 10), pady=(12, 6), sticky="ew")
        self.scan_entry.bind("<Return>", self._on_scan_submit)
        self.scan_entry.bind("<KP_Enter>", self._on_scan_submit)
        self.scan_entry.bind("<Tab>", self._on_scan_tab)
        self.scan_entry.bind("<KeyPress>", self._on_scan_key_press)
        self.scan_entry.bind("<KeyRelease>", self._on_scan_key_release)

        self.match_badge = ctk.CTkLabel(
            scan_frame,
            text="",
            width=64,
            font=("Yu Gothic UI", 12, "bold"),
        )
        self.match_badge.grid(row=0, column=2, padx=(0, 8), pady=(12, 6))

        self.auto_submit_var = tk.BooleanVar(value=True)
        self.auto_submit_chk = ctk.CTkCheckBox(
            scan_frame,
            text="自動登録",
            variable=self.auto_submit_var,
            width=86,
            font=("Yu Gothic UI", 12),
            command=self._focus_scan_entry,
        )
        self.auto_submit_chk.grid(row=0, column=3, padx=(0, 10), pady=(12, 6))

        self.add_btn = ctk.CTkButton(scan_frame, text="手動登録", width=84, height=38, command=self._on_scan_submit)
        self.add_btn.grid(row=0, column=4, padx=(0, 14), pady=(12, 6))

        ctk.CTkLabel(scan_frame, text="メモ", font=("Yu Gothic UI", 13, "bold")).grid(
            row=1, column=0, padx=(14, 10), pady=(4, 12), sticky="w"
        )
        self.memo_entry = ctk.CTkEntry(
            scan_frame,
            placeholder_text="任意のメモを入力（Enterでバーコード欄へ戻ります）",
            font=("Yu Gothic UI", 13),
            height=34,
        )
        self.memo_entry.grid(row=1, column=1, columnspan=3, padx=(0, 10), pady=(4, 12), sticky="ew")
        self.memo_entry.bind("<Return>", lambda _e: self._focus_scan_entry())

        ctk.CTkButton(
            scan_frame,
            text="クリア",
            width=84,
            height=34,
            fg_color="#64748B",
            hover_color="#475569",
            command=self._clear_memo,
        ).grid(row=1, column=4, padx=(0, 14), pady=(4, 12))

        # 4. スキャンリスト（Treeview）
        table_frame = ctk.CTkFrame(self, corner_radius=8)
        table_frame.grid(row=3, column=0, padx=16, pady=6, sticky="nsew")
        table_frame.grid_columnconfigure(0, weight=1)
        table_frame.grid_rowconfigure(1, weight=1)

        table_header = ctk.CTkFrame(table_frame, fg_color="transparent")
        table_header.grid(row=0, column=0, columnspan=2, padx=12, pady=(10, 4), sticky="ew")
        table_header.grid_columnconfigure(0, weight=1)

        self.count_label = ctk.CTkLabel(
            table_header,
            text="未送信リスト: 0 件（ユニークのみ記録）",
            font=("Yu Gothic UI", 13, "bold"),
            anchor="w",
        )
        self.count_label.grid(row=0, column=0, sticky="w")

        ctk.CTkButton(
            table_header,
            text="送信リストから復旧",
            width=136,
            height=28,
            fg_color="#2563EB",
            hover_color="#1D4ED8",
            command=self._open_restore_dialog,
        ).grid(row=0, column=1, padx=(0, 8))

        ctk.CTkButton(
            table_header,
            text="選択行を削除",
            width=110,
            height=28,
            fg_color="#64748B",
            hover_color="#475569",
            command=self._delete_selected,
        ).grid(row=0, column=2, padx=(0, 8))

        ctk.CTkButton(
            table_header,
            text="全クリア",
            width=84,
            height=28,
            fg_color="#DC2626",
            hover_color="#B91C1C",
            command=self._clear_all,
        ).grid(row=0, column=3)

        style = ttk.Style()
        style.configure("Scan.Treeview", font=("Yu Gothic UI", 11), rowheight=28)
        style.configure("Scan.Treeview.Heading", font=("Yu Gothic UI", 11, "bold"))

        columns = ("no", "scanned_at", "barcode", "operator", "location", "inventory_location", "memo")
        self.tree = ttk.Treeview(
            table_frame,
            columns=columns,
            show="headings",
            style="Scan.Treeview",
            selectmode="extended",
        )
        self.tree.heading("no", text="No")
        self.tree.heading("scanned_at", text="読み取り日時")
        self.tree.heading("barcode", text="バーコード")
        self.tree.heading("operator", text="担当者")
        self.tree.heading("location", text="ロケーション")
        self.tree.heading("inventory_location", text="在庫場所(G列)")
        self.tree.heading("memo", text="メモ")

        self.tree.column("no", width=38, anchor="center", stretch=False)
        self.tree.column("scanned_at", width=130, anchor="center", stretch=False)
        self.tree.column("barcode", width=140, anchor="w", stretch=True)
        self.tree.column("operator", width=78, anchor="w", stretch=False)
        self.tree.column("location", width=90, anchor="w", stretch=False)
        self.tree.column("inventory_location", width=95, anchor="w", stretch=False)
        self.tree.column("memo", width=120, anchor="w", stretch=True)

        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)

        self.tree.grid(row=1, column=0, padx=(12, 0), pady=(0, 12), sticky="nsew")
        scrollbar.grid(row=1, column=1, padx=(0, 12), pady=(0, 12), sticky="ns")

        # 5. フッター（ステータス + GAS一括送信ボタン）
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=4, column=0, padx=16, pady=(6, 14), sticky="ew")
        footer.grid_columnconfigure(0, weight=1)

        self.feedback_label = ctk.CTkLabel(
            footer,
            text="スキャン待機中",
            font=("Yu Gothic UI", 12),
            anchor="w",
        )
        self.feedback_label.grid(row=0, column=0, padx=(4, 12), sticky="ew")

        self.cancel_send_btn = ctk.CTkButton(
            footer,
            text="送信中止",
            width=88,
            height=42,
            font=("Yu Gothic UI", 12, "bold"),
            fg_color="#64748B",
            hover_color="#475569",
            command=self._on_sync_cancel,
        )

        self.send_btn = ctk.CTkButton(
            footer,
            text="ブラウザ経由でGASへ一括送信",
            width=230,
            height=42,
            font=("Yu Gothic UI", 14, "bold"),
            fg_color="#16A34A",
            hover_color="#15803D",
            command=self._on_send_clicked,
        )
        self.send_btn.grid(row=0, column=2, sticky="e")

    def _focus_scan_entry(self) -> None:
        self.scan_entry.focus_set()

    def _clear_memo(self) -> None:
        self.memo_entry.delete(0, "end")
        self._focus_scan_entry()

    def _rebuild_location_menu(self, locations: list[str]) -> None:
        """ロケーション一覧を自然順昇順＆ハイフン階層小メニューとして構築する。"""
        self._current_locations = sort_names_ascending(locations) or ["倉庫A"]
        if self._location_menu is not None:
            try:
                self._location_menu.destroy()
            except tk.TclError:
                pass

        root_menu = tk.Menu(self, tearoff=0, font=("Yu Gothic UI", 11))
        tree_nodes = build_location_tree(self._current_locations)
        self._populate_location_menu(root_menu, tree_nodes)
        self._location_menu = root_menu

    def _populate_location_menu(self, menu: tk.Menu, nodes: list[LocationMenuNode]) -> None:
        for node in nodes:
            if node.children:
                sub_menu = tk.Menu(menu, tearoff=0, font=("Yu Gothic UI", 11))
                if node.full_value is not None:
                    val = node.full_value
                    sub_menu.add_command(label=val, command=lambda v=val: self._select_location(v))
                    sub_menu.add_separator()
                self._populate_location_menu(sub_menu, node.children)
                menu.add_cascade(label=node.label, menu=sub_menu)
            elif node.full_value is not None:
                val = node.full_value
                menu.add_command(label=node.label, command=lambda v=val: self._select_location(v))

    def _show_location_menu(self) -> None:
        if self._location_menu is None:
            self._rebuild_location_menu(self._current_locations)
        assert self._location_menu is not None
        x = self.location_btn.winfo_rootx()
        y = self.location_btn.winfo_rooty() + self.location_btn.winfo_height()
        try:
            self._location_menu.tk_popup(x, y)
        finally:
            self._location_menu.grab_release()

    def _select_location(self, value: str) -> None:
        self.location_var.set(value)
        self.location_btn.configure(text=f"{value}  ▼")
        self._on_selector_changed(value)

    def _apply_inventory_locations(self) -> None:
        """在庫ファイルのG列(場所)が読み込めていればロケーションドロップダウンへ自動反映する。"""
        if self.inventory.loaded and self.inventory.locations:
            locs = self.inventory.locations
            self._rebuild_location_menu(locs)
            selected = self.cfg.last_location if self.cfg.last_location in self._current_locations else self._current_locations[0]
            self.location_var.set(selected)
            self.location_btn.configure(text=f"{selected}  ▼")
            self.cfg.last_location = selected
            self.inventory_label.configure(text=self._inventory_status, text_color="#15803D")
        else:
            self.inventory_label.configure(text=self._inventory_status, text_color="#64748B")

    def _reload_inventory(self) -> None:
        self.inventory, self._inventory_status = load_inventory_from_dir(BASE_DIR)
        self._apply_inventory_locations()
        self._set_feedback(self._inventory_status, "#0284C7")
        self._focus_scan_entry()

    def _on_selector_changed(self, _value: str) -> None:
        self.cfg.last_operator = self.operator_var.get()
        self.cfg.last_location = self.location_var.get()
        save_config(CONFIG_PATH, self.cfg)
        self._focus_scan_entry()

    def _poll_scanner_status(self) -> None:
        scanners = find_connected_scanners(self.cfg.scanner_vid, self.cfg.scanner_pid)
        if scanners:
            dev = scanners[0]
            self.status_dot.configure(text_color="#16A34A")
            self.scanner_label.configure(
                text=f"スキャナー接続中: {dev.vendor_name} (VID_{dev.vid} / PID_{dev.pid})"
            )
        else:
            self.status_dot.configure(text_color="#DC2626")
            target = (
                f"VID_{self.cfg.scanner_vid}"
                + (f" / PID_{self.cfg.scanner_pid}" if self.cfg.scanner_pid else "")
                if self.cfg.scanner_vid
                else "自動検知対象"
            )
            self.scanner_label.configure(text=f"スキャナー未接続 ({target})")

        self.after(POLL_INTERVAL_MS, self._poll_scanner_status)

    def _cancel_auto_submit(self) -> None:
        if self._auto_submit_after_id is not None:
            try:
                self.after_cancel(self._auto_submit_after_id)
            except tk.TclError:
                pass
            self._auto_submit_after_id = None

    def _on_scan_tab(self, _event: object = None) -> str:
        self._on_scan_submit()
        return "break"

    def _on_scan_key_press(self, event: tk.Event) -> None:
        if event.keysym in ("Return", "KP_Enter", "Tab", "Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R"):
            return
        # 編集キー・ペースト操作（Ctrl+V 等）は確実に手入力として扱う
        if event.keysym in ("BackSpace", "Delete", "Left", "Right", "Home", "End") or (event.state & 0x4):
            self._cancel_auto_submit()
            self.input_classifier.mark_manual_edit()
            return
        if event.char and event.char.isprintable():
            if not self.scan_entry.get():
                self.input_classifier.reset()
            self.input_classifier.record_char()

    def _on_scan_key_release(self, event: tk.Event) -> None:
        current_text = self.scan_entry.get()
        if not current_text:
            self._cancel_auto_submit()
            self.input_classifier.reset()
            return
        if not self.auto_submit_var.get():
            return
        if event.keysym in ("Return", "KP_Enter", "Tab", "Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R"):
            return
        self._cancel_auto_submit()
        if self.input_classifier.is_scanner_input(current_text):
            self._auto_submit_after_id = self.after(AUTO_SUBMIT_DELAY_MS, self._on_scan_submit)

    def _on_scan_submit(self, _event: object = None) -> None:
        self._cancel_auto_submit()
        self.input_classifier.reset()
        raw_value = self.scan_entry.get()
        self.scan_entry.delete(0, "end")

        code = normalize_barcode(raw_value)
        if not code:
            self._focus_scan_entry()
            return

        selected_location = self.location_var.get()
        memo_text = self.memo_entry.get().strip()
        match = self.inventory.match_scan(code, selected_location)

        added, rec, msg = self.store.add_scan(
            raw_barcode=code,
            operator=self.operator_var.get(),
            location=selected_location,
            inventory_location=match.inventory_location_text,
            memo=memo_text,
        )
        if added and rec is not None:
            self._append_row_to_tree(len(self.store), rec)
            self._update_count_label()

            if match.status == "ok":
                _play_beep("ok")
                self.match_badge.configure(text="OK", text_color="#16A34A")
                self._set_feedback(f"{msg}  [照合: OK]", "#16A34A")
            elif match.status == "mismatch":
                _play_beep("alert")
                self.match_badge.configure(text="不一致", text_color="#DC2626")
                self._set_feedback(f"{msg}  [{match.message}]", "#DC2626")
                messagebox.showwarning(
                    "場所不一致アラート",
                    f"バーコード: {code}\n"
                    f"選択ロケーション: {selected_location}\n"
                    f"在庫ファイルの場所(G列): {match.inventory_location_text or '(空欄)'}\n\n"
                    "在庫データと場所が一致しません。",
                )
            elif match.status == "not_found":
                _play_beep("alert")
                self.match_badge.configure(text="未登録", text_color="#DC2626")
                self._set_feedback(f"{msg}  [{match.message}]", "#DC2626")
                messagebox.showwarning(
                    "ロット未登録アラート",
                    f"バーコード: {code}\n"
                    "在庫ファイル（H列）に一致するロットが見つかりませんでした。",
                )
            else:
                _play_beep("plain_ok")
                self.match_badge.configure(text="", text_color="#475569")
                self._set_feedback(msg, "#16A34A")
        else:
            _play_beep("dup")
            self.match_badge.configure(text="重複", text_color="#D97706")
            self._set_feedback(msg, "#D97706")

        self._focus_scan_entry()

    def _append_row_to_tree(self, index_no: int, rec: ScanRecord) -> None:
        # 最新行を先頭に表示して目視確認しやすくする
        self.tree.insert(
            "",
            0,
            values=(
                index_no,
                rec.scanned_at,
                rec.barcode,
                rec.operator,
                rec.location,
                rec.inventory_location,
                rec.memo,
            ),
        )

    def _refresh_table(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for idx, rec in enumerate(self.store.records, start=1):
            self._append_row_to_tree(idx, rec)
        self._update_count_label()

    def _update_count_label(self) -> None:
        self.count_label.configure(text=f"未送信リスト: {len(self.store)} 件（ユニークのみ記録）")

    def _set_feedback(self, text: str, color: str | None = None) -> None:
        if color:
            self.feedback_label.configure(text=text, text_color=color)
        else:
            self.feedback_label.configure(text=text)

    def _delete_selected(self) -> None:
        selected_ids = self.tree.selection()
        if not selected_ids:
            return
        codes = {str(self.tree.item(item_id, "values")[2]) for item_id in selected_ids}
        removed = self.store.remove_by_barcodes(codes)
        if removed > 0:
            self._refresh_table()
            self._set_feedback(f"{removed} 件を削除しました。", "#475569")
        self._focus_scan_entry()

    def _clear_all(self) -> None:
        if len(self.store) == 0:
            return
        if not messagebox.askyesno("確認", f"未送信の {len(self.store)} 件をすべて削除しますか？"):
            return
        self.store.clear()
        self._refresh_table()
        self._set_feedback("リストをクリアしました。", "#475569")
        self._focus_scan_entry()

    def _open_settings(self) -> None:
        SettingsDialog(self, self.cfg)

    def apply_config_changes(self) -> None:
        sorted_operators = sort_names_ascending(self.cfg.operators or ["TEAM A"])
        self.operator_menu.configure(values=sorted_operators)
        if self.cfg.last_operator not in sorted_operators:
            self.cfg.last_operator = sorted_operators[0]
        self.operator_var.set(self.cfg.last_operator)
        if not (self.inventory.loaded and self.inventory.locations):
            self._rebuild_location_menu(self.cfg.locations or ["倉庫A"])
            selected = self.cfg.last_location if self.cfg.last_location in self._current_locations else self._current_locations[0]
            self.location_var.set(selected)
            self.location_btn.configure(text=f"{selected}  ▼")
            self.cfg.last_location = selected
        self._set_feedback("設定を保存しました。", "#2563EB")
        self._focus_scan_entry()

    def _on_close(self) -> None:
        self._cancel_auto_submit()
        self.browser_sender.close()
        self.destroy()

    def _open_restore_dialog(self) -> None:
        batches = self.store.load_send_batches()
        if not batches:
            self._set_feedback("復旧可能な送信履歴がありません。", "#475569")
            self._focus_scan_entry()
            return
        SendHistoryRestoreDialog(self, batches)

    def restore_from_history(self, records: list[ScanRecord]) -> None:
        restored, skipped = self.store.restore_records(records)
        self._refresh_table()
        if restored > 0:
            msg = f"送信リストから {restored} 件を未送信リストへ復旧しました。"
            if skipped > 0:
                msg += f"（重複 {skipped} 件スキップ）"
            self._set_feedback(msg, "#2563EB")
        else:
            self._set_feedback(f"すべて未送信リストに登録済みでした（重複 {skipped} 件）。", "#D97706")
        self._focus_scan_entry()

    def _on_send_clicked(self) -> None:
        if self._is_sending:
            return
        records = self.store.records
        if not records:
            self._set_feedback("送信対象のデータがありません。", "#475569")
            self._focus_scan_entry()
            return
        if not self.cfg.gas_url:
            messagebox.showwarning(
                "GAS URL未設定",
                "設定画面からGASのWebアプリURLを登録してください。",
            )
            self._open_settings()
            return

        self._is_sending = True
        self._sending_records = list(records)
        self.send_btn.configure(state="disabled", text=f"送信中 ({len(records)}件)...")
        self.cancel_send_btn.grid(row=0, column=1, padx=(0, 8), sticky="e")
        self._set_feedback(f"バックグラウンドで {len(records)} 件を送信中...（そのまま次のスキャンができます）", "#2563EB")

        started, msg = self.browser_sender.start(
            gas_url=self.cfg.gas_url,
            records=self._sending_records,
            on_callback=self._on_browser_callback,
            open_browser=True,
        )
        if not started:
            failed_records = list(self._sending_records)
            self._is_sending = False
            self._sending_records = []
            self.cancel_send_btn.grid_forget()
            self.send_btn.configure(state="normal", text="ブラウザ経由でGASへ一括送信")
            self.store.append_send_batch("failed", msg, failed_records)
            _play_beep("alert")
            self._set_feedback(f"送信失敗: {msg}", "#DC2626")
            self._focus_scan_entry()
            return

        # 待機ポップアップは出さず、即座に次のスキャンができるようフォーカスを戻す
        self._focus_scan_entry()

    def _on_browser_callback(self, ok: bool, msg: str) -> None:
        self.after(0, self._on_send_finished, ok, msg, list(self._sending_records))

    def _on_sync_cancel(self) -> None:
        if not self._is_sending:
            return
        cancelled_records = list(self._sending_records)
        self.browser_sender.close()
        self._is_sending = False
        self._sending_records = []
        self.cancel_send_btn.grid_forget()
        self.send_btn.configure(state="normal", text="ブラウザ経由でGASへ一括送信")
        self.store.append_send_batch("cancelled", "ユーザーにより送信中止", cancelled_records)
        self._set_feedback("バックグラウンド送信を中止しました（データは未送信リストに保持されています）。", "#475569")
        self._focus_scan_entry()

    def _on_send_finished(self, ok: bool, msg: str, sent_records: list[ScanRecord]) -> None:
        if not self._is_sending:
            return
        self.browser_sender.close()
        self._is_sending = False
        self._sending_records = []
        self.cancel_send_btn.grid_forget()
        self.send_btn.configure(state="normal", text="ブラウザ経由でGASへ一括送信")

        sent_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if ok:
            self.store.append_history_csv(sent_records, sent_at)
            self.store.append_send_batch("success", msg, sent_records, sent_at)
            self.store.remove_exact_records(sent_records)
            self._refresh_table()
            _play_beep("sent")
            self._set_feedback(f"{msg}（送信済み分をリストから自動削除しました）", "#16A34A")
        else:
            self.store.append_send_batch("failed", msg, sent_records, sent_at)
            _play_beep("alert")
            self._set_feedback(f"送信失敗: {msg}（未送信リストは保持されています）", "#DC2626")

        self._focus_scan_entry()


def main() -> None:
    app = BarcodeScannerApp()
    app.mainloop()


if __name__ == "__main__":
    main()
