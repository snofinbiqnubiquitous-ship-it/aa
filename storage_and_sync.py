"""
スキャン結果のユニーク管理・ローカル永続化・GAS一括送信モジュール。
"""

from __future__ import annotations

import csv
import html
import json
import secrets
import threading
import unicodedata
import webbrowser
from dataclasses import asdict, dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import requests


@dataclass(frozen=True)
class ScanRecord:
    """1件のスキャンデータ。"""

    scanned_at: str
    barcode: str
    operator: str
    location: str
    inventory_location: str = ""
    memo: str = ""


@dataclass
class SendBatchRecord:
    """GAS送信1回分（成功・失敗・中止）の履歴バッチ。"""

    batch_id: str
    attempted_at: str
    status: str  # "success" | "failed" | "cancelled"
    message: str
    records: list[ScanRecord]


@dataclass
class AppConfig:
    """アプリ設定。"""

    gas_url: str = ""
    scanner_vid: str = "0C2E"
    scanner_pid: str = "1181"
    operators: list[str] | None = None
    locations: list[str] | None = None
    last_operator: str = ""
    last_location: str = ""
    request_timeout_sec: int = 30

    def __post_init__(self) -> None:
        if not self.operators:
            self.operators = [f"TEAM {chr(c)}" for c in range(ord("A"), ord("J") + 1)]
        if not self.locations:
            self.locations = ["倉庫A", "倉庫B", "検品エリア"]
        if not self.last_operator or self.last_operator not in self.operators:
            self.last_operator = self.operators[0]
        if not self.last_location or self.last_location not in self.locations:
            self.last_location = self.locations[0]


def normalize_barcode(raw_value: str) -> str:
    """全角文字や前後空白を正規化したバーコード文字列を返す。"""
    normalized = unicodedata.normalize("NFKC", raw_value)
    return normalized.strip()


def load_config(config_path: Path) -> AppConfig:
    """config.json を読み込む。存在しない場合はデフォルト設定を作成して返す。"""
    if not config_path.exists():
        cfg = AppConfig()
        save_config(config_path, cfg)
        return cfg

    with config_path.open("r", encoding="utf-8") as f:
        data: dict[str, Any] = json.load(f)

    return AppConfig(
        gas_url=str(data.get("gas_url", "")).strip(),
        scanner_vid=str(data.get("scanner_vid", "0C2E")).strip().upper(),
        scanner_pid=str(data.get("scanner_pid", "1181")).strip().upper(),
        operators=[str(x).strip() for x in data.get("operators", []) if str(x).strip()],
        locations=[str(x).strip() for x in data.get("locations", []) if str(x).strip()],
        last_operator=str(data.get("last_operator", "")).strip(),
        last_location=str(data.get("last_location", "")).strip(),
        request_timeout_sec=int(data.get("request_timeout_sec", 30)),
    )


def save_config(config_path: Path, cfg: AppConfig) -> None:
    """config.json をUTF-8で保存する。"""
    tmp_path = config_path.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(asdict(cfg), f, ensure_ascii=False, indent=2)
    tmp_path.replace(config_path)


class ScanStore:
    """
    未送信バーコードリストのユニーク管理およびローカルJSON永続化を行うクラス。
    """

    def __init__(
        self,
        pending_path: Path,
        history_csv_path: Path,
        send_log_path: Path | None = None,
    ) -> None:
        self.pending_path = pending_path
        self.history_csv_path = history_csv_path
        self.send_log_path = send_log_path or history_csv_path.with_name("send_batches.json")
        self._records: list[ScanRecord] = []
        self._code_set: set[str] = set()
        self.load_pending()

    @property
    def records(self) -> list[ScanRecord]:
        return list(self._records)

    def __len__(self) -> int:
        return len(self._records)

    def load_pending(self) -> None:
        """未送信バックアップJSONを読み込む。"""
        self._records.clear()
        self._code_set.clear()
        if not self.pending_path.exists():
            return

        with self.pending_path.open("r", encoding="utf-8") as f:
            raw_list = json.load(f)

        for item in raw_list:
            code = normalize_barcode(str(item.get("barcode", "")))
            if not code or code in self._code_set:
                continue
            rec = ScanRecord(
                scanned_at=str(item.get("scanned_at", "")),
                barcode=code,
                operator=str(item.get("operator", "")),
                location=str(item.get("location", "")),
                inventory_location=str(item.get("inventory_location", "")),
                memo=str(item.get("memo", "")),
            )
            self._records.append(rec)
            self._code_set.add(code)

    def _save_pending(self) -> None:
        """未送信リストをアトミックにJSON保存する。"""
        tmp_path = self.pending_path.with_suffix(".json.tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump([asdict(r) for r in self._records], f, ensure_ascii=False, indent=2)
        tmp_path.replace(self.pending_path)

    def add_scan(
        self,
        raw_barcode: str,
        operator: str,
        location: str,
        inventory_location: str = "",
        memo: str = "",
        scanned_at: str | None = None,
    ) -> tuple[bool, ScanRecord | None, str]:
        """
        バーコードをユニーク判定して追加する。
        戻り値: (追加成功か, 追加されたScanRecord, メッセージ)
        """
        code = normalize_barcode(raw_barcode)
        if not code:
            return False, None, "空のバーコードは無視しました。"

        if code in self._code_set:
            return False, None, f"重複スキップ: {code}（すでにリストに登録済み）"

        timestamp = scanned_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rec = ScanRecord(
            scanned_at=timestamp,
            barcode=code,
            operator=operator.strip(),
            location=location.strip(),
            inventory_location=inventory_location.strip(),
            memo=memo.strip(),
        )
        self._records.append(rec)
        self._code_set.add(code)
        self._save_pending()
        return True, rec, f"登録: {code}"

    def remove_by_barcodes(self, barcodes: set[str]) -> int:
        """指定したバーコードをリストから削除する。"""
        before = len(self._records)
        self._records = [r for r in self._records if r.barcode not in barcodes]
        self._code_set = {r.barcode for r in self._records}
        removed = before - len(self._records)
        if removed > 0:
            self._save_pending()
        return removed

    def remove_exact_records(self, sent_records: list[ScanRecord]) -> int:
        """送信スナップショットと一致する(barcode, scanned_at)のみをリストから削除する。"""
        sent_keys = {(r.barcode, r.scanned_at) for r in sent_records}
        before = len(self._records)
        self._records = [r for r in self._records if (r.barcode, r.scanned_at) not in sent_keys]
        self._code_set = {r.barcode for r in self._records}
        removed = before - len(self._records)
        if removed > 0:
            self._save_pending()
        return removed

    def restore_records(self, records: list[ScanRecord]) -> tuple[int, int]:
        """送信リストから指定レコードを未送信リストへ復旧する。(復旧件数, 重複スキップ件数)を返す。"""
        restored = 0
        skipped = 0
        for rec in records:
            code = normalize_barcode(rec.barcode)
            if not code:
                continue
            if code in self._code_set:
                skipped += 1
                continue
            restored_rec = ScanRecord(
                scanned_at=rec.scanned_at,
                barcode=code,
                operator=rec.operator,
                location=rec.location,
                inventory_location=rec.inventory_location,
                memo=rec.memo,
            )
            self._records.append(restored_rec)
            self._code_set.add(code)
            restored += 1
        if restored > 0:
            self._save_pending()
        return restored, skipped

    def clear(self) -> None:
        """未送信リストを全件クリアする。"""
        self._records.clear()
        self._code_set.clear()
        self._save_pending()

    def append_history_csv(self, sent_records: list[ScanRecord], sent_at: str) -> None:
        """送信完了レコードをUTF-8(BOM付)CSVに追記する。"""
        if not sent_records:
            return
        file_exists = self.history_csv_path.exists()
        with self.history_csv_path.open("a", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            if not file_exists:
                writer.writerow(
                    ["読み取り日時", "バーコード", "担当者", "ロケーション", "在庫場所(G列)", "メモ", "送信日時"]
                )
            writer.writerows(
                [
                    [
                        r.scanned_at,
                        r.barcode,
                        r.operator,
                        r.location,
                        r.inventory_location,
                        r.memo,
                        sent_at,
                    ]
                    for r in sent_records
                ]
            )

    def append_send_batch(
        self,
        status: str,
        message: str,
        records: list[ScanRecord],
        attempted_at: str | None = None,
        max_batches: int = 50,
    ) -> SendBatchRecord:
        """送信バッチ履歴（成功/失敗/中止）をローカルJSONへ追記する。"""
        timestamp = attempted_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        batch = SendBatchRecord(
            batch_id=secrets.token_hex(6),
            attempted_at=timestamp,
            status=status,
            message=message,
            records=[
                ScanRecord(
                    scanned_at=r.scanned_at,
                    barcode=r.barcode,
                    operator=r.operator,
                    location=r.location,
                    inventory_location=r.inventory_location,
                    memo=r.memo,
                )
                for r in records
            ],
        )
        batches = self._load_send_log_only()
        batches.insert(0, batch)
        batches = batches[:max_batches]

        tmp_path = self.send_log_path.with_suffix(".json.tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump([asdict(b) for b in batches], f, ensure_ascii=False, indent=2)
        tmp_path.replace(self.send_log_path)
        return batch

    def _load_send_log_only(self) -> list[SendBatchRecord]:
        if not self.send_log_path.exists():
            return []
        try:
            with self.send_log_path.open("r", encoding="utf-8") as f:
                raw_list = json.load(f)
        except Exception:
            return []

        batches: list[SendBatchRecord] = []
        for item in raw_list:
            recs: list[ScanRecord] = []
            for r in item.get("records", []):
                code = normalize_barcode(str(r.get("barcode", "")))
                if not code:
                    continue
                recs.append(
                    ScanRecord(
                        scanned_at=str(r.get("scanned_at", "")),
                        barcode=code,
                        operator=str(r.get("operator", "")),
                        location=str(r.get("location", "")),
                        inventory_location=str(r.get("inventory_location", "")),
                        memo=str(r.get("memo", "")),
                    )
                )
            if not recs:
                continue
            batches.append(
                SendBatchRecord(
                    batch_id=str(item.get("batch_id", "")),
                    attempted_at=str(item.get("attempted_at", "")),
                    status=str(item.get("status", "success")),
                    message=str(item.get("message", "")),
                    records=recs,
                )
            )
        return batches

    def load_send_batches(self) -> list[SendBatchRecord]:
        """送信リスト履歴（JSON優先、未作成時はsent_history.csvから構築）を新しい順で返す。"""
        batches = self._load_send_log_only()
        if batches:
            return batches
        if not self.history_csv_path.exists():
            return []

        grouped: dict[str, list[ScanRecord]] = {}
        try:
            with self.history_csv_path.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    code = normalize_barcode(str(row.get("バーコード", "")))
                    if not code:
                        continue
                    sent_at = str(row.get("送信日時", "")).strip() or "履歴"
                    rec = ScanRecord(
                        scanned_at=str(row.get("読み取り日時", "")),
                        barcode=code,
                        operator=str(row.get("担当者", "")),
                        location=str(row.get("ロケーション", "")),
                        inventory_location=str(row.get("在庫場所(G列)", "")),
                        memo=str(row.get("メモ", "")),
                    )
                    grouped.setdefault(sent_at, []).append(rec)
        except Exception:
            return []

        result: list[SendBatchRecord] = []
        for sent_at, recs in sorted(grouped.items(), key=lambda x: x[0], reverse=True):
            result.append(
                SendBatchRecord(
                    batch_id=f"csv_{sent_at}",
                    attempted_at=sent_at,
                    status="success",
                    message=f"GASへ {len(recs)} 件を送信済み",
                    records=recs,
                )
            )
        return result


def send_records_to_gas(
    gas_url: str,
    records: list[ScanRecord],
    timeout_sec: int = 30,
) -> tuple[bool, str]:
    """
    GAS WebアプリへJSON配列を一括POST送信する。
    戻り値: (成功フラグ, 結果メッセージ)
    """
    url = gas_url.strip()
    if not url:
        return False, "GASのWebアプリURLが設定されていません。設定画面からURLを入力してください。"
    if not url.startswith(("https://", "http://")):
        return False, "GASのWebアプリURLは https:// で始まる形式で入力してください。"
    if not records:
        return False, "送信対象のデータがありません。"

    payload = {
        "records": [asdict(r) for r in records],
    }

    try:
        response = requests.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            timeout=timeout_sec,
            allow_redirects=True,
        )
    except requests.RequestException as exc:
        return False, f"通信エラーが発生しました: {exc}"

    if response.status_code != 200:
        return False, f"送信に失敗しました (HTTP {response.status_code})"

    try:
        body = response.json()
    except ValueError:
        snippet = response.text[:120].replace("\n", " ")
        return (
            False,
            f"GASからJSON以外の応答が返りました（デプロイ権限を確認してください）: {snippet}",
        )

    if body.get("status") == "ok":
        inserted = body.get("inserted", len(records))
        return True, f"GASへ {inserted} 件を一括送信しました。"

    err_msg = body.get("message", "不明なエラー")
    return False, f"GAS側でエラーが発生しました: {err_msg}"


def build_auto_post_html(gas_url: str, payload_json: str, callback_url: str) -> str:
    """GASへフォームPOSTを自動実行する一時HTMLを生成する。"""
    esc_url = html.escape(gas_url, quote=True)
    esc_payload = html.escape(payload_json, quote=True)
    esc_callback = html.escape(callback_url, quote=True)
    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="utf-8">
  <title>GASへ送信中...</title>
  <style>
    body {{ font-family: "Yu Gothic UI", sans-serif; padding: 32px; color: #1e293b; background: #f8fafc; }}
    .card {{ max-width: 520px; margin: 40px auto; background: #fff; border: 1px solid #cbd5e1; border-radius: 10px; padding: 24px; }}
    button {{ margin-top: 12px; padding: 10px 18px; background: #2563eb; color: #fff; border: none; border-radius: 6px; cursor: pointer; font-size: 14px; }}
  </style>
</head>
<body>
  <div class="card">
    <h2>Google Apps Script へ一括送信中...</h2>
    <p>自動的に画面が切り替わります。切り替わらない場合は下のボタンを押してください。</p>
    <form id="gasForm" method="POST" action="{esc_url}" accept-charset="UTF-8">
      <input type="hidden" name="payload" value="{esc_payload}">
      <input type="hidden" name="callback_url" value="{esc_callback}">
      <button type="submit">送信を実行</button>
    </form>
  </div>
  <script>
    window.addEventListener("load", function () {{
      document.getElementById("gasForm").submit();
    }});
  </script>
</body>
</html>
"""


class BrowserGasSender:
    """
    既定ブラウザのGoogle認証セッションを利用して、
    「アクセスできるユーザー：自分のみ」のGASへフォームPOST送信するクラス。
    """

    def __init__(self) -> None:
        self._server: HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._token: str = ""
        self._done_event = threading.Event()
        self.result: tuple[bool, str] | None = None
        self.send_url: str = ""
        self.callback_url: str = ""

    def start(
        self,
        gas_url: str,
        records: list[ScanRecord],
        on_callback: Callable[[bool, str], None] | None = None,
        open_browser: bool = True,
    ) -> tuple[bool, str]:
        """一時ローカルサーバーを起動し、既定ブラウザで自動POSTページを開く。"""
        url = gas_url.strip()
        if not url:
            return False, "GASのWebアプリURLが設定されていません。設定画面からURLを入力してください。"
        if not url.startswith(("https://", "http://")):
            return False, "GASのWebアプリURLは https:// で始まる形式で入力してください。"
        if not records:
            return False, "送信対象のデータがありません。"

        self.close()
        self._token = secrets.token_urlsafe(16)
        self._done_event.clear()
        self.result = None

        payload_json = json.dumps({"records": [asdict(r) for r in records]}, ensure_ascii=False)
        sender_ref = self
        record_count = len(records)

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _send_cors_headers(self) -> None:
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
                self.send_header("Access-Control-Allow-Private-Network", "true")

            def do_OPTIONS(self) -> None:
                self.send_response(204)
                self._send_cors_headers()
                self.end_headers()

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                token = (qs.get("token") or [""])[0]

                if token != sender_ref._token:
                    self.send_response(403)
                    self.end_headers()
                    return

                if parsed.path == "/send":
                    html_doc = build_auto_post_html(url, payload_json, sender_ref.callback_url)
                    body_bytes = html_doc.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(body_bytes)))
                    self.end_headers()
                    self.wfile.write(body_bytes)
                    return

                if parsed.path == "/callback":
                    status = (qs.get("status") or ["error"])[0]
                    inserted = (qs.get("inserted") or [str(record_count)])[0]
                    message = (qs.get("message") or [""])[0]

                    if status == "ok":
                        res_tuple = (True, f"GASへ {inserted} 件を一括送信しました。")
                    else:
                        res_tuple = (False, f"GAS側でエラーが発生しました: {message or '不明なエラー'}")

                    if sender_ref.result is None:
                        sender_ref.result = res_tuple
                        sender_ref._done_event.set()
                        if on_callback is not None:
                            on_callback(res_tuple[0], res_tuple[1])

                    resp_bytes = b'{"received":true}'
                    self.send_response(200)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(resp_bytes)))
                    self.end_headers()
                    self.wfile.write(resp_bytes)
                    return

                self.send_response(404)
                self.end_headers()

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        port = self._server.server_address[1]
        self.send_url = f"http://127.0.0.1:{port}/send?token={self._token}"
        self.callback_url = f"http://127.0.0.1:{port}/callback?token={self._token}"

        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

        if open_browser:
            webbrowser.open(self.send_url)

        return True, "ブラウザで送信画面を開きました。完了通知を待機しています..."

    def wait_for_callback(self, timeout_sec: float = 60.0) -> tuple[bool, str] | None:
        """コールバック受信まで待機する（テスト・同期利用向け）。"""
        if self._done_event.wait(timeout=timeout_sec):
            return self.result
        return None

    def close(self) -> None:
        """ローカル一時サーバーを停止する。"""
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except OSError:
                pass
            self._server = None
        self._thread = None
