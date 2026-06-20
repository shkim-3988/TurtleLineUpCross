"""
기준선 상향 돌파 스캐너 V5
- HTS 수식: (H+L+C)/3 + (H-L), 버퍼 없음
- CrossDetector / check_breakout / baseline 계산 단일 정합성
- TR watchdog, 에러 처리, 로그인 실패 UI, atomic 파일 저장
- 전일 거래량, 전일 거래대금, 전체주식수 수집 및 시가총액 계산/출력 기능 추가
"""
import csv
import json
import logging
import os
import sys
import tempfile
from datetime import datetime
from collections import deque
from typing import Dict, Any, List, Optional, Set

from PyQt5.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QTableWidget, QTableWidgetItem,
    QMessageBox, QLabel, QProgressBar, QHeaderView, QDialog, QPushButton,
    QHBoxLayout, QTextEdit
)
from PyQt5.QtCore import QTimer, Qt
from PyQt5.QtGui import QFont
from PyQt5.QAxContainer import QAxWidget
import webbrowser

try:
    from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas
    from matplotlib.figure import Figure
    import matplotlib as mpl
    import matplotlib.font_manager as fm
    MATPLOTLIB_AVAILABLE = True
except ImportError:
    MATPLOTLIB_AVAILABLE = False

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

# Matplotlib 한글 폰트 (앱 시작 시 1회)
_MPL_FONT_CONFIGURED = False


def _configure_mpl_font():
    global _MPL_FONT_CONFIGURED
    if _MPL_FONT_CONFIGURED or not MATPLOTLIB_AVAILABLE:
        return
    available = {font.name for font in fm.fontManager.ttflist}
    for name in ("Malgun Gothic", "AppleGothic", "NanumGothic", "Arial Unicode MS"):
        if name in available:
            mpl.rcParams["font.family"] = name
            break
    mpl.rcParams["axes.unicode_minus"] = False
    _MPL_FONT_CONFIGURED = True


########################################################
# 기준선 수식 (HTS 동일, 버퍼 없음)
########################################################
def compute_baseline(high: float, low: float, close: float) -> float:
    """기준선 = (고가 + 저가 + 종가) / 3 + (고가 - 저가)"""
    return (low + high + close) / 3 + (high - low)


def is_above_baseline(price: float, baseline: float) -> bool:
    """버퍼 없이 현재가가 기준선 위인지 판단."""
    return price > baseline


########################################################
# 안전한 숫자 변환
########################################################
def safe_int(value) -> int:
    value = str(value).strip()
    if value in ("", "-"):
        return 0
    try:
        return abs(int(value))
    except (ValueError, TypeError):
        return 0


def atomic_write_json(filename: str, data: dict) -> None:
    """crash 시 파일 손상 방지를 위한 atomic JSON 저장."""
    dir_name = os.path.dirname(filename) or "."
    fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp_path, filename)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


########################################################
# Data Manager
########################################################
class DataManager:
    MAX_PREVDAY_CACHE_BYTES = 50 * 1024 * 1024

    def __init__(self):
        self.prev_day: Dict[str, dict] = {}
        self.baseline: Dict[str, float] = {}
        self.recent_ticks: Dict[str, deque] = {}
        self.current_price: Dict[str, int] = {}
        self.breakout_time: Dict[str, str] = {}
        self.was_below_baseline: Dict[str, bool] = {}

    def _apply_prev_ohlc(self, code: str, high: int, low: int, close: int, date: str = "",
                         volume: int = 0, amount: int = 0, shares: int = 0, market_cap: int = 0) -> None:
        row = {
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
            "amount": amount,
            "shares": shares,
            "market_cap": market_cap
        }
        if date:
            row["date"] = date
        self.prev_day[code] = row
        bl = compute_baseline(high, low, close)
        self.baseline[code] = bl
        if close < bl:
            self.was_below_baseline[code] = True

    def set_prev_day(self, code, high, low, close, date=None, volume=0, amount=0, shares=0, market_cap=0):
        self._apply_prev_ohlc(code, high, low, close, date or "", volume, amount, shares, market_cap)

    def add_prev_day_rows(self, code, rows, today_str=None):
        if not rows:
            return

        r = None
        for row in rows:
            if today_str and row.get("date") >= today_str:
                continue
            r = row
            break

        if r is None:
            r = rows[0]

        self._apply_prev_ohlc(
            code,
            r.get("high", 0),
            r.get("low", 0),
            r.get("close", 0),
            r.get("date", ""),
            volume=r.get("volume", 0),
            amount=r.get("amount", 0),
            shares=r.get("shares", 0),
            market_cap=r.get("market_cap", 0),
        )

    def get_baseline(self, code: str) -> Optional[float]:
        return self.baseline.get(code)

    def update_recent_tick(self, code, price):
        self.current_price[code] = price
        if code not in self.recent_ticks:
            self.recent_ticks[code] = deque(maxlen=2)
        self.recent_ticks[code].append(price)

    def check_breakout(self, code, price) -> bool:
        """기준선 아래→위 상향 돌파 이벤트 (버퍼 없음, 상태 변경)."""
        baseline = self.baseline.get(code)
        if baseline is None or price <= 0:
            return False

        if is_above_baseline(price, baseline):
            if self.was_below_baseline.get(code, False):
                self.was_below_baseline[code] = False
                if code not in self.breakout_time:
                    self.breakout_time[code] = datetime.now().strftime("%H:%M:%S")
                return True
        else:
            self.was_below_baseline[code] = True

        return False

    def snapshot_status(self, code: str) -> Dict[str, Any]:
        """읽기 전용 상태 (CrossDetector / 상세창 공용)."""
        prev_ohlc = self.prev_day.get(code)
        price = self.current_price.get(code, 0)
        baseline = self.baseline.get(code)

        result = {
            "code": code,
            "prev_high": None,
            "prev_low": None,
            "prev_close": None,
            "today_price": price,
            "baseline": baseline,
            "cross": False,
            "lineup": False,
            "breakout_recorded": code in self.breakout_time,
            "breakout_time": self.breakout_time.get(code, ""),
            "was_below_baseline": self.was_below_baseline.get(code, False),
        }

        if not prev_ohlc or price <= 0 or baseline is None:
            return result

        result["prev_high"] = prev_ohlc.get("high")
        result["prev_low"] = prev_ohlc.get("low")
        result["prev_close"] = prev_ohlc.get("close")

        above = is_above_baseline(price, baseline)
        result["cross"] = above
        result["lineup"] = above

        return result

    def load_prevday_file(self, filename, today_str=None):
        if not os.path.exists(filename):
            return {}

        file_size = os.path.getsize(filename)
        if file_size > self.MAX_PREVDAY_CACHE_BYTES:
            logger.info(
                "전일 캐시 파일이 너무 큽습니다(%s bytes). 재수집합니다.", f"{file_size:,}"
            )
            return {}

        try:
            with open(filename, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (MemoryError, json.JSONDecodeError, OSError) as e:
            logger.info("전일 캐시 파일 로드 실패(%s). 재수집합니다.", e)
            return {}

        if data.get("date") != today_str:
            logger.info(
                "이전 캐시(%s)가 오늘(%s)과 달라 재수집합니다.",
                data.get("date"), today_str,
            )
            return {}

        self.prev_day = data.get("prev_day", {})
        self.baseline = {}
        self.was_below_baseline = {}

        for code, row in self.prev_day.items():
            high = row.get("high", 0)
            low = row.get("low", 0)
            close = row.get("close", 0)
            volume = row.get("volume", 0)
            amount = row.get("amount", 0)
            shares = row.get("shares", 0)
            market_cap = row.get("market_cap", 0)
            self._apply_prev_ohlc(
                code, high, low, close, row.get("date", ""),
                volume=volume, amount=amount, shares=shares, market_cap=market_cap
            )

        return data.get("names", {})

    def save_prevday_file(self, filename, names):
        today_str = datetime.now().strftime("%Y%m%d")
        data = {
            "date": today_str,
            "prev_day": self.prev_day,
            "baseline": self.baseline,
            "names": names,
        }
        try:
            atomic_write_json(filename, data)
        except Exception as e:
            logger.error("prevday JSON 파일 저장 실패: %s", e)

        # Save CSV file automatically
        csv_filename = filename.replace(".json", ".csv")
        try:
            with open(csv_filename, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow([
                    "기준일자", "전일일자", "종목코드", "종목명", 
                    "전일고가", "전일저가", "전일종가", "기준가격",
                    "전일거래량", "전일거래대금", "전체주식수", "시가총액"
                ])
                for code in sorted(self.prev_day):
                    row = self.prev_day[code]
                    writer.writerow([
                        today_str,
                        row.get("date", ""),
                        code,
                        names.get(code, ""),
                        row.get("high", ""),
                        row.get("low", ""),
                        row.get("close", ""),
                        f"{self.baseline.get(code, 0):.2f}" if code in self.baseline else "",
                        row.get("volume", 0),
                        row.get("amount", 0),
                        row.get("shares", 0),
                        row.get("market_cap", 0),
                    ])
            logger.info("prevday CSV 파일 저장 완료: %s", csv_filename)
        except Exception as e:
            logger.error("prevday CSV 파일 저장 실패: %s", e)

    def save_close_snapshot(self, filename):
        data = {
            "current_price": self.current_price,
            "saved_at": datetime.now().isoformat(),
        }
        try:
            atomic_write_json(filename, data)
        except Exception as e:
            logger.warning("close snapshot 저장 실패: %s", e)

    def load_close_snapshot(self, filename):
        try:
            with open(filename, "r", encoding="utf-8") as f:
                data = json.load(f)
            snap = data.get("current_price", {})
            for code, price in snap.items():
                if self.current_price.get(code, 0) == 0:
                    self.current_price[code] = price
                    baseline = self.baseline.get(code)
                    if baseline and price > 0 and price <= baseline:
                        self.was_below_baseline[code] = True
        except (OSError, json.JSONDecodeError, KeyError) as e:
            logger.warning("close snapshot 로드 실패: %s", e)


########################################################
# Cross / Lineup (DataManager 정합성 래퍼)
########################################################
class CrossDetector:
    """DataManager.snapshot_status() 기반 — 별도 수식/버퍼 없음."""

    def __init__(self, data_manager: DataManager):
        self.dm = data_manager

    def detect(self, code: str) -> Dict[str, Any]:
        status = self.dm.snapshot_status(code)
        status["기준라인"] = status.pop("baseline")
        return status


########################################################
# Kiwoom API Wrapper
########################################################
class Kiwoom(QAxWidget):
    DEBUG = False
    INCLUDE_QUOTE_REALTIME = False
    TR_INTERVAL_MS = 350
    TR_TIMEOUT_MS = 15000
    MAX_TR_RETRY = 3

    LOGIN_ERRORS = {
        -100: "사용자 정보 교환 실패",
        -101: "서버 접속 실패",
        -102: "버전 처리 실패",
    }

    @staticmethod
    def _to_int(value, default: int = 0) -> int:
        """Kiwoom COM 반환값(문자열/빈값)을 안전하게 int로 변환."""
        if value is None:
            return default
        text = str(value).strip()
        if text in ("", "-"):
            return default
        try:
            return int(text)
        except ValueError:
            return default

    @staticmethod
    def _is_tr_response_error(err_code, msg1="", msg2="") -> bool:
        """
        OnReceiveTrData err_code 판정.
        Kiwoom은 정상 응답 시 err_code가 '' 또는 '0'(문자열)로 온다.
        `err_code != 0` 비교는 이 경우 전부 오류로 오판한다.
        """
        code_str = str(err_code).strip() if err_code is not None else ""
        if code_str in ("", "0"):
            return False
        try:
            return int(code_str) != 0
        except ValueError:
            return bool(code_str)

    def get_listed_shares(self, code: str) -> int:
        try:
            res = self.dynamicCall("KOA_Functions(QString, QString)", "GetMasterListedStockCntEx", code)
            if res:
                return abs(int(str(res).strip()))
        except Exception as e:
            logger.debug("GetMasterListedStockCntEx 실패: %s", e)
        try:
            res = self.dynamicCall("GetMasterListedStockCnt(QString)", code)
            if res is not None:
                return abs(int(res))
        except Exception as e:
            logger.debug("GetMasterListedStockCnt 실패: %s", e)
        return 0

    def __init__(self, data_manager, parent=None):
        super().__init__(parent)
        self.setControl("KHOPENAPI.KHOpenAPICtrl.1")
        self.data = data_manager

        self._set_signal_slots()
        self.login()

        self.tr_queue = deque()
        self.is_tr_running = False
        self.codes: List[str] = []
        self.code_index: Dict[str, int] = {}
        self.names: Dict[str, str] = {}

        self.tr_total = 0
        self.tr_count = 0
        self.tr_retry: Dict[str, int] = {}

        self.gui = None
        self.real_started = False
        self.real_registered = False

        self.current_code = None
        self.current_screen_no = None
        self.current_rqname = None

        self._temp_prev_rows: Dict[str, list] = {}
        self.tr_watchdog: Optional[QTimer] = None

        self.outside_price_queue = deque()
        self.outside_price_mode = False
        self.price_total = 0
        self.price_count = 0
        self.collecting_prevday = False
        self.prevday_page = 0
        self.prevday_current_code = None
        self.prevday_loaded = False
        self.prevday_exists = False
        self.outside_full_scan_done = False

        self._init_today_paths()

        self.close_timer = QTimer()
        self.close_timer.timeout.connect(self._on_minute_tick)
        self.close_timer.start(60000)

        self.outside_price_poll_interval = 300000  # 5분
        self.outside_price_poll_timer = QTimer()
        self.outside_price_poll_timer.timeout.connect(self._outside_price_poll_tick)

    def _init_today_paths(self):
        self.today = datetime.now().strftime("%Y%m%d")
        self.base_dir = os.path.dirname(os.path.abspath(__file__))
        self.prevday_file = os.path.join(self.base_dir, f"prevday_{self.today}.json")
        self.close_snapshot_file = os.path.join(
            self.base_dir, f"close_snapshot_{self.today}.json"
        )
        self.snapshot_saved = False

    def _set_signal_slots(self):
        self.OnEventConnect.connect(self._event_connect)
        self.OnReceiveTrData.connect(self._receive_tr_data)
        self.OnReceiveRealData.connect(self._receive_real_data)

    def login(self):
        self.dynamicCall("CommConnect()")

    def _event_connect(self, err_code):
        if self._to_int(err_code) == 0:
            self.load_codes()
            return

        err_int = self._to_int(err_code, default=-999)
        msg = self.LOGIN_ERRORS.get(
            err_int, f"로그인 실패 (코드: {err_code})"
        )
        logger.error("Kiwoom 로그인 실패: %s", msg)
        if self.gui:
            QMessageBox.critical(
                self.gui,
                "로그인 실패",
                f"{msg}\n\n키움 HTS 로그인 후 프로그램을 재시작하세요.",
            )
            self.gui.label_progress.setText(f"로그인 실패: {msg}")

    def _screen_no_for_code(self, code: str, base: int = 9000) -> str:
        idx = self.code_index.get(code, 0)
        return str(base + (idx % 80))

    def _cancel_tr_watchdog(self):
        if self.tr_watchdog and self.tr_watchdog.isActive():
            self.tr_watchdog.stop()
        self.tr_watchdog = None

    def _start_tr_watchdog(self, on_timeout):
        self._cancel_tr_watchdog()
        self.tr_watchdog = QTimer()
        self.tr_watchdog.setSingleShot(True)
        self.tr_watchdog.timeout.connect(on_timeout)
        self.tr_watchdog.start(self.TR_TIMEOUT_MS)

    def _on_tr_timeout(self):
        if not self.is_tr_running:
            return
        code = self.current_code or "?"
        rq = self.current_rqname or "?"
        logger.warning("TR 타임아웃: %s (%s)", code, rq)
        self._finish_tr_with_retry_or_skip(code, rq)

    def _clear_tr_retry(self, code: str, rqname: str):
        self.tr_retry.pop(f"{rqname}:{code}", None)

    def _release_tr_slot(self):
        self._cancel_tr_watchdog()
        self.is_tr_running = False
        self.current_code = None
        self.current_screen_no = None
        self.current_rqname = None

    def _requeue_after_comm_overload(self, code: str, rqname: str, delay_ms: int = 1200):
        """CommRqData ret=-200 (TR 과부하) 시 재시도 카운트 없이 대기 후 재요청."""
        self._release_tr_slot()
        logger.debug("TR 과부하 대기: %s (%s), %sms 후 재시도", code, rqname, delay_ms)
        if rqname == "일봉요청":
            self.tr_queue.appendleft(("opt10081", code))
            QTimer.singleShot(delay_ms, self.process_tr_queue)
        elif rqname == "현재가조회":
            self.outside_price_queue.appendleft(code)
            QTimer.singleShot(delay_ms, self.process_price_queue)

    def _finish_tr_with_retry_or_skip(self, code: str, rqname: str):
        self._release_tr_slot()
        retry_key = f"{rqname}:{code}"
        retries = self.tr_retry.get(retry_key, 0) + 1
        self.tr_retry[retry_key] = retries

        if rqname == "일봉요청" and retries <= self.MAX_TR_RETRY:
            logger.info("TR 재시도 %s/%s: %s", retries, self.MAX_TR_RETRY, code)
            self.tr_queue.appendleft(("opt10081", code))
            QTimer.singleShot(self.TR_INTERVAL_MS, self.process_tr_queue)
        elif rqname == "현재가조회" and retries <= self.MAX_TR_RETRY:
            logger.info("현재가 TR 재시도 %s/%s: %s", retries, self.MAX_TR_RETRY, code)
            self.outside_price_queue.appendleft(code)
            QTimer.singleShot(self.TR_INTERVAL_MS, self.process_price_queue)
        else:
            logger.warning("TR skip (재시도 초과): %s (%s)", code, rqname)
            if rqname == "일봉요청":
                self.tr_count += 1
                if self.gui:
                    self.gui.update_progress(self.tr_count, self.tr_total)
                QTimer.singleShot(self.TR_INTERVAL_MS, self.process_tr_queue)
            elif rqname == "현재가조회":
                self.price_count += 1
                QTimer.singleShot(self.TR_INTERVAL_MS, self.process_price_queue)

    def _on_minute_tick(self):
        self._check_date_rollover()
        self._check_market_close()

    def _check_date_rollover(self):
        today = datetime.now().strftime("%Y%m%d")
        if today == self.today:
            return
        logger.info("날짜 변경 감지: %s → %s. 경로를 갱신합니다.", self.today, today)
        self.today = today
        self._init_today_paths()
        self.snapshot_saved = False
        self.outside_full_scan_done = False
        self.prevday_loaded = False
        self.prevday_exists = False
        self.real_started = False
        self.real_registered = False
        if self.gui:
            self.gui.refresh_breakout_file_path(self.today, self.base_dir)

    def load_codes(self):
        kospi = self.dynamicCall("GetCodeListByMarket(QString)", "0").split(";")
        kosdaq = self.dynamicCall("GetCodeListByMarket(QString)", "10").split(";")
        self.codes = [c for c in kospi + kosdaq if c]
        self.code_index = {code: i for i, code in enumerate(self.codes)}

        for code in self.codes:
            name = self.dynamicCall("GetMasterCodeName(QString)", code)
            self.names[code] = name

        loaded_names = self.data.load_prevday_file(self.prevday_file, self.today)
        if loaded_names:
            self.names.update(loaded_names)
            self.prevday_loaded = True
            self.prevday_exists = True

            # Print to screen (console) when loaded from cache
            print("\n=================== 전일 캐시 데이터 로드 완료 및 시가총액 계산 결과 (일부 표시) ===================")
            print(f"{'종목코드':<8} | {'종목명':<16} | {'전일종가':<8} | {'기준가격':<10} | {'전일거래량':<12} | {'전일거래대금':<12} | {'전체주식수':<14} | {'시가총액':<16}")
            print("-" * 115)
            preview_count = 0
            for code in sorted(self.data.prev_day):
                row = self.data.prev_day[code]
                name = self.names.get(code, "")
                close = row.get("close", 0)
                bl = self.data.baseline.get(code, 0)
                vol = row.get("volume", 0)
                amt = row.get("amount", 0)
                shs = row.get("shares", 0)
                mc = row.get("market_cap", 0)
                if preview_count < 30:
                    print(f"{code:<8} | {name:<16} | {close:8,} | {bl:10.2f} | {vol:12,} | {amt:12,} | {shs:14,} | {mc:16,}")
                    preview_count += 1
                else:
                    break
            print("-" * 115)
            print(f"... 총 {len(self.data.prev_day)}개 종목 캐시 로드 완료 ...\n")
        else:
            self.prevday_loaded = False
            self.prevday_exists = False

        self.tr_total = len(self.codes)
        self.tr_count = self.tr_total
        if self.gui:
            self.gui.update_progress(self.tr_count, self.tr_total)
            self.gui.label_progress.setText(
                f"전일 데이터 파일 로드 완료: {self.tr_count}/{self.tr_total}"
            )

        if self.prevday_exists:
            if os.path.exists(self.close_snapshot_file):
                self.data.load_close_snapshot(self.close_snapshot_file)
            if not self.is_market_open():
                self.request_outside_hours_prices()
                if not self.outside_price_poll_timer.isActive():
                    self.outside_price_poll_timer.start(self.outside_price_poll_interval)
            else:
                self.start_real()
        else:
            self.request_prev_day_all()

    def request_prev_day_all(self):
        if self.prevday_exists or self.prevday_loaded:
            return

        self.collecting_prevday = True
        self.dynamicCall("SetRealRemove(QString, QString)", "ALL", "ALL")

        for code in self.codes:
            self.tr_queue.append(("opt10081", code))

        self.tr_total = len(self.tr_queue)
        self.tr_count = 0
        self.process_tr_queue()

    def process_tr_queue(self):
        if self.is_tr_running or self.tr_queue:
            if self.is_tr_running:
                return
            tr, code = self.tr_queue.popleft()
            self.is_tr_running = True
            if self.gui:
                done = self.tr_total - len(self.tr_queue)
                self.gui.label_progress.setText(
                    f"전일 데이터 수집: {code} ({done}/{self.tr_total})"
                )
            if tr == "opt10081":
                self.request_daily(code)
            return

        if (not self.real_started and self.tr_count == self.tr_total and self.tr_total > 0):
            self.data.save_prevday_file(self.prevday_file, self.names)

            # Print to screen (console) when collection completes
            print("\n=================== 전일 데이터 수집 완료 및 시가총액 계산 결과 (일부 표시) ===================")
            print(f"{'종목코드':<8} | {'종목명':<16} | {'전일종가':<8} | {'기준가격':<10} | {'전일거래량':<12} | {'전일거래대금':<12} | {'전체주식수':<14} | {'시가총액':<16}")
            print("-" * 115)
            preview_count = 0
            for code in sorted(self.data.prev_day):
                row = self.data.prev_day[code]
                name = self.names.get(code, "")
                close = row.get("close", 0)
                bl = self.data.baseline.get(code, 0)
                vol = row.get("volume", 0)
                amt = row.get("amount", 0)
                shs = row.get("shares", 0)
                mc = row.get("market_cap", 0)
                if preview_count < 30:
                    print(f"{code:<8} | {name:<16} | {close:8,} | {bl:10.2f} | {vol:12,} | {amt:12,} | {shs:14,} | {mc:16,}")
                    preview_count += 1
                else:
                    break
            print("-" * 115)
            print(f"... 총 {len(self.data.prev_day)}개 종목 수집 완료 (출력파일 저장 완료: {self.prevday_file.replace('.json', '.csv')}) ...\n")

            self.collecting_prevday = False
            self.prevday_exists = True
            self.prevday_loaded = True
            self.prevday_current_code = None
            self.prevday_page = 0
            if self.is_market_open():
                self.start_real()
            else:
                self.request_outside_hours_prices()
                if not self.outside_price_poll_timer.isActive():
                    self.outside_price_poll_timer.start(self.outside_price_poll_interval)

    def request_daily(self, code):
        self.dynamicCall("SetRealRemove(QString, QString)", "ALL", code)

        screen_no = str(1000 + (self.tr_count % 80))
        self.current_code = code
        self.prevday_current_code = code
        self.prevday_page = 1
        self.current_screen_no = screen_no
        self.current_rqname = "일봉요청"

        self.dynamicCall("SetInputValue(QString, QString)", "종목코드", code)
        self.dynamicCall("SetInputValue(QString, QString)", "기준일자", self.today)
        self.dynamicCall("SetInputValue(QString, QString)", "수정주가구분", "1")
        ret = self.dynamicCall(
            "CommRqData(QString, QString, int, QString)",
            "일봉요청", "opt10081", 0, screen_no,
        )
        ret_int = self._to_int(ret, default=-999)

        if ret_int == -200:
            self._requeue_after_comm_overload(code, "일봉요청")
            return
        if ret_int != 0:
            logger.warning("일봉요청 실패: %s, ret=%s", code, ret)
            self._finish_tr_with_retry_or_skip(code, "일봉요청")
            return

        self._start_tr_watchdog(self._on_tr_timeout)

        if self.gui:
            current_index = self.tr_total - len(self.tr_queue)
            self.gui.label_progress.setText(
                f"전일 데이터 수집: {code} page {self.prevday_page} "
                f"({current_index}/{self.tr_total})"
            )

    def is_market_open(self) -> bool:
        now = datetime.now()
        if now.weekday() >= 5:
            return False
        t = now.hour * 60 + now.minute
        return 9 * 60 <= t <= 15 * 60 + 30

    def _get_outside_poll_codes(self) -> List[str]:
        codes: Set[str] = set()
        for code, flag in self.data.was_below_baseline.items():
            if flag:
                codes.add(code)
        codes.update(self.data.breakout_time.keys())
        if self.gui:
            codes.update(self.gui.realtime_rows.keys())
            codes.update(self.gui.breakout_rows.keys())
        if codes:
            return sorted(codes)
        if not self.outside_full_scan_done:
            return list(self.codes)
        return []

    def request_outside_hours_prices(self):
        if self.is_tr_running or self.collecting_prevday or self.tr_queue:
            QTimer.singleShot(2000, self.request_outside_hours_prices)
            return

        poll_codes = self._get_outside_poll_codes()
        if not poll_codes:
            return

        if len(poll_codes) == len(self.codes):
            self.outside_full_scan_done = True

        self.outside_price_queue = deque(poll_codes)
        self.outside_price_mode = True
        self.price_total = len(self.outside_price_queue)
        self.price_count = 0
        if self.gui:
            self.gui.label_realtime.setText(
                f"[시간외] 현재가 조회 중… ({self.price_total}종목)"
            )
        self.process_price_queue()

    def process_price_queue(self):
        if self.is_tr_running or self.tr_queue:
            return
        if not self.outside_price_queue:
            if self.outside_price_mode:
                self.outside_price_mode = False
                if self.is_market_open():
                    self.start_real()
                elif not self.outside_price_poll_timer.isActive():
                    self.outside_price_poll_timer.start(self.outside_price_poll_interval)
            return

        code = self.outside_price_queue.popleft()
        self.is_tr_running = True
        self.request_current_price(code)

    def request_current_price(self, code):
        self.dynamicCall("SetRealRemove(QString, QString)", "ALL", code)
        screen_no = self._screen_no_for_code(code, 9000)
        self.current_code = code
        self.current_screen_no = screen_no
        self.current_rqname = "현재가조회"

        self.dynamicCall("SetInputValue(QString, QString)", "종목코드", code)
        ret = self.dynamicCall(
            "CommRqData(QString, QString, int, QString)",
            "현재가조회", "opt10001", 0, screen_no,
        )
        ret_int = self._to_int(ret, default=-999)

        if ret_int == -200:
            self._requeue_after_comm_overload(code, "현재가조회")
            return
        if ret_int != 0:
            logger.warning("현재가조회 요청 실패: %s, ret=%s", code, ret)
            self._finish_tr_with_retry_or_skip(code, "현재가조회")
            return

        self._start_tr_watchdog(self._on_tr_timeout)

    def _outside_price_poll_tick(self):
        if self.is_market_open():
            self.outside_price_poll_timer.stop()
            self.start_real()
            return
        if self.outside_price_mode or self.is_tr_running or self.tr_queue:
            return
        self.request_outside_hours_prices()

    def _check_market_close(self):
        now = datetime.now()
        if (now.hour > 15) or (now.hour == 15 and now.minute >= 30):
            if not self.snapshot_saved:
                self.data.save_close_snapshot(self.close_snapshot_file)
                self.snapshot_saved = True

    def _receive_tr_data(self, screen_no, rqname, trcode, recordname,
                         prev_next, data_len, err_code, msg1, msg2):
        self._cancel_tr_watchdog()

        if rqname == "일봉요청":
            code = self.dynamicCall(
                "GetCommData(QString, QString, int, QString)",
                trcode, rqname, 0, "종목코드",
            ).strip()

            repeat_cnt = int(self.dynamicCall(
                "GetRepeatCnt(QString, QString)", trcode, rqname
            ) or 0)

            if self._is_tr_response_error(err_code, msg1, msg2) and repeat_cnt == 0:
                code_key = self.current_code or code or "?"
                logger.warning(
                    "TR 오류: %s (%s) err=%s msg=%s %s",
                    code_key, rqname, err_code, msg1, msg2,
                )
                self._finish_tr_with_retry_or_skip(code_key, rqname)
                return

            shares = self.get_listed_shares(code)

            rows = []
            for i in range(repeat_cnt):
                date = self.dynamicCall(
                    "GetCommData(QString, QString, int, QString)",
                    trcode, rqname, i, "일자",
                ).strip()
                high = safe_int(self.dynamicCall(
                    "GetCommData(QString, QString, int, QString)",
                    trcode, rqname, i, "고가",
                ))
                low = safe_int(self.dynamicCall(
                    "GetCommData(QString, QString, int, QString)",
                    trcode, rqname, i, "저가",
                ))
                close = safe_int(self.dynamicCall(
                    "GetCommData(QString, QString, int, QString)",
                    trcode, rqname, i, "현재가",
                ))
                volume = safe_int(self.dynamicCall(
                    "GetCommData(QString, QString, int, QString)",
                    trcode, rqname, i, "거래량",
                ))
                amount = safe_int(self.dynamicCall(
                    "GetCommData(QString, QString, int, QString)",
                    trcode, rqname, i, "거래대금",
                ))
                market_cap = close * shares
                rows.append({
                    "date": date,
                    "high": high,
                    "low": low,
                    "close": close,
                    "volume": volume,
                    "amount": amount,
                    "shares": shares,
                    "market_cap": market_cap
                })

            if code not in self._temp_prev_rows:
                self._temp_prev_rows[code] = []
            self._temp_prev_rows[code].extend(rows)

            accumulated = self._temp_prev_rows.pop(code, [])
            seen = set()
            uniq = []
            for r in accumulated:
                key = (r.get("date"), r.get("close"))
                if key in seen:
                    continue
                seen.add(key)
                uniq.append(r)
            self.data.add_prev_day_rows(code, uniq, self.today)
            self.tr_count += 1
            self._clear_tr_retry(code, rqname)

        elif rqname == "현재가조회":
            code = self.dynamicCall(
                "GetCommData(QString, QString, int, QString)",
                trcode, rqname, 0, "종목코드",
            ).strip()
            price = safe_int(self.dynamicCall(
                "GetCommData(QString, QString, int, QString)",
                trcode, rqname, 0, "현재가",
            ))

            if self._is_tr_response_error(err_code, msg1, msg2) and price <= 0:
                code_key = self.current_code or code or "?"
                logger.warning(
                    "TR 오류: %s (%s) err=%s msg=%s %s",
                    code_key, rqname, err_code, msg1, msg2,
                )
                self._finish_tr_with_retry_or_skip(code_key, rqname)
                return

            self.data.update_recent_tick(code, price)
            self._clear_tr_retry(code, rqname)
            if self.gui:
                self.gui.update_realtime_label(code, self.names.get(code, ""), price)
                if self.data.check_breakout(code, price):
                    self.gui.queue_breakout(code, self.names.get(code, ""), price)
            self._release_tr_slot()
            self.price_count += 1
            QTimer.singleShot(self.TR_INTERVAL_MS, self.process_price_queue)
            return

        if self.gui:
            self.gui.update_progress(self.tr_count, self.tr_total)

        self._release_tr_slot()
        QTimer.singleShot(self.TR_INTERVAL_MS, self.process_tr_queue)

    def start_real(self):
        if self.real_registered:
            return

        if not self.prevday_exists:
            if self.tr_total > 0 and self.tr_count < self.tr_total:
                QTimer.singleShot(1000, self.start_real)
                return

        if self.outside_price_poll_timer.isActive():
            self.outside_price_poll_timer.stop()

        self.real_started = True
        self.real_registered = True

        for chunk_index, start in enumerate(range(0, len(self.codes), 90)):
            code_list = ";".join(self.codes[start:start + 90])
            screen_no_trade = str(2000 + chunk_index * 2)
            screen_no_quote = str(2001 + chunk_index * 2)
            self.dynamicCall(
                "SetRealReg(QString, QString, QString, QString)",
                screen_no_trade, code_list, "10", "0",
            )
            if self.INCLUDE_QUOTE_REALTIME:
                self.dynamicCall(
                    "SetRealReg(QString, QString, QString, QString)",
                    screen_no_quote, code_list, "10;11;12;13;16;17", "0",
                )

        if self.gui:
            mode = "체결+호가" if self.INCLUDE_QUOTE_REALTIME else "체결"
            self.gui.label_realtime.setText(f"실시간 데이터 수신 시작됨 ({mode})")

    def _receive_real_data(self, code, real_type, real_data):
        if not self.real_started:
            return

        if real_type == "주식체결":
            price = safe_int(self.dynamicCall("GetCommRealData(QString, int)", code, 10))
            self.data.update_recent_tick(code, price)

            if self.gui:
                name = self.names.get(code, "")
                self.gui.queue_realtime_update(code, name, price)
                if self.data.check_breakout(code, price):
                    self.gui.queue_breakout(code, name, price)

        elif real_type == "주식호가" and self.INCLUDE_QUOTE_REALTIME:
            price = safe_int(self.dynamicCall("GetCommRealData(QString, int)", code, 10))
            if price <= 0:
                return
            if self.data.current_price.get(code, 0) == 0:
                self.data.update_recent_tick(code, price)
            else:
                self.data.current_price[code] = price

            if self.gui:
                name = self.names.get(code, "")
                self.gui.queue_realtime_update(code, name, price)
                if self.data.check_breakout(code, price):
                    self.gui.queue_breakout(code, name, price)


########################################################
# Scanner + GUI
########################################################
class ScannerGUI(QWidget):
    def __init__(self, kiwoom, data_manager):
        super().__init__()
        self.kiwoom = kiwoom
        self.data = data_manager
        self.detector = CrossDetector(data_manager)

        self.label_progress = QLabel("전일 데이터 수집 준비 중…")
        self.label_realtime = QLabel("실시간 데이터 대기 중…")
        self.label_processing = QLabel("")
        self.label_processing.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.label_processing.setMinimumWidth(300)

        self.progress = QProgressBar()
        self.progress.setValue(0)
        self.progress.setFormat("%v/%m (%p%)")
        self.progress.setTextVisible(True)
        self.progress.setStyleSheet(
            "QProgressBar { text-align: center; } "
            "QProgressBar::chunk { background-color: #0078d7; }"
        )

        self.table = QTableWidget()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["종목코드", "종목명", "현재가", "돌파시간"])

        self.realtime_table = QTableWidget()
        self.realtime_table.setColumnCount(5)
        self.realtime_table.setHorizontalHeaderLabels(
            ["종목코드", "종목명", "체결가격", "기준가격", "시간"]
        )
        self.realtime_rows = {}
        self.realtime_codes_order = deque()
        self.max_realtime_rows = 200
        self.pending_realtime = {}
        self.pending_breakouts = {}
        self.max_flush_rows = 50
        self.breakout_rows = {}
        self.breakout_dirty = False

        today = getattr(self.kiwoom, "today", datetime.now().strftime("%Y%m%d"))
        base_dir = getattr(self.kiwoom, "base_dir", os.path.dirname(os.path.abspath(__file__)))
        self.breakout_file = os.path.join(base_dir, f"breakout_v4_{today}.csv")

        self.realtime_update_timer = QTimer(self)
        self.realtime_update_timer.timeout.connect(self.flush_realtime_updates)
        self.realtime_update_timer.start(200)

        self.breakout_save_timer = QTimer(self)
        self.breakout_save_timer.setSingleShot(True)
        self.breakout_save_timer.timeout.connect(self.save_breakout_file)
        app = QApplication.instance()
        if app:
            app.aboutToQuit.connect(self.flush_breakout_file)

        try:
            font = QFont("Segoe UI", 9)
            self.realtime_table.setFont(font)
            h = self.realtime_table.horizontalHeader()
            h.setSectionResizeMode(QHeaderView.Interactive)
            h.setStretchLastSection(True)
            self.realtime_table.setColumnWidth(0, 80)
            self.realtime_table.setColumnWidth(1, 150)
            self.realtime_table.setColumnWidth(2, 90)
            self.realtime_table.setColumnWidth(3, 90)
            self.realtime_table.setColumnWidth(4, 80)
        except Exception as e:
            logger.debug("테이블 폰트 설정 실패: %s", e)

        self.realtime_table.setSortingEnabled(False)
        self.table.setSortingEnabled(False)

        layout = QVBoxLayout()
        layout.addWidget(self.label_progress)
        layout.addWidget(self.progress)
        h_realtime = QHBoxLayout()
        h_realtime.addWidget(self.label_realtime)
        h_realtime.addWidget(self.label_processing)
        layout.addLayout(h_realtime)
        layout.addWidget(self.realtime_table)
        layout.addWidget(self.table)
        self.setLayout(layout)

        self.setWindowTitle("기준선 상향 돌파 스캐너 Version4 (안정화)")
        self.resize(800, 600)

        self.realtime_table.cellDoubleClicked.connect(self.on_realtime_row_doubleclicked)
        self.table.cellDoubleClicked.connect(self.on_main_row_doubleclicked)

        self.show()

    def refresh_breakout_file_path(self, today: str, base_dir: str):
        self.breakout_file = os.path.join(base_dir, f"breakout_v4_{today}.csv")
        self.breakout_dirty = False

    def update_progress(self, current, total):
        if total <= 0:
            self.progress.setRange(0, 1)
            self.progress.setValue(0)
            percent = 0
        else:
            self.progress.setRange(0, total)
            self.progress.setValue(current)
            percent = int((current / total) * 100)
        self.progress.setFormat(f"{current}/{total} ({percent}%)")
        self.label_progress.setText(
            f"전일 데이터 수집: {current}/{total} ({percent}%)"
        )

    def queue_realtime_update(self, code, name, price):
        self.pending_realtime[code] = (name, price)

    def queue_breakout(self, code, name, price):
        time_str = self.data.breakout_time.get(code) or datetime.now().strftime("%H:%M:%S")
        self.pending_breakouts[code] = (name, price, time_str)

    def flush_realtime_updates(self):
        if not self.pending_realtime and not self.pending_breakouts:
            return

        if self.pending_realtime:
            update_keys = list(self.pending_realtime.keys())[:self.max_flush_rows]
            updates = []
            for code in update_keys:
                value = self.pending_realtime.pop(code, None)
                if value:
                    updates.append((code, value))

            last_code = last_name = None
            last_price = None
            batch_time = datetime.now().strftime("%H:%M:%S")
            last_time = batch_time
            self.realtime_table.setUpdatesEnabled(False)
            try:
                for code, (name, price) in updates:
                    last_code, last_name, last_price, last_time = code, name, price, batch_time
                    self.apply_realtime_update(code, name, price, batch_time)
            finally:
                self.realtime_table.setUpdatesEnabled(True)
                self.realtime_table.viewport().update()

            if last_code is not None:
                baseline = self.data.get_baseline(last_code) or 0
                baseline_text = f"{baseline:,}원" if baseline else "-"
                self.label_realtime.setText(
                    f"[실시간] {last_code} {last_name} {last_price:,}원 "
                    f"기준가 {baseline_text} ({last_time})"
                )
                self.label_processing.setText(
                    f"{last_code}  {last_name}  {last_price:,}원  "
                    f"기준가 {baseline_text}  {last_time}"
                )

        if self.pending_breakouts:
            for code, (name, price, time_str) in list(self.pending_breakouts.items()):
                self.add_or_update_breakout_row(code, name, price, time_str)
            self.pending_breakouts.clear()

        if self.pending_realtime:
            QTimer.singleShot(50, self.flush_realtime_updates)

    def apply_realtime_update(self, code, name, price, time_str):
        if code in self.realtime_rows:
            row = self.realtime_rows[code]
        else:
            if len(self.realtime_rows) < self.max_realtime_rows:
                row = len(self.realtime_rows)
                self.realtime_table.insertRow(row)
            else:
                oldest = self.realtime_codes_order.popleft()
                row = self.realtime_rows.pop(oldest)
            self.realtime_rows[code] = row
            self.realtime_codes_order.append(code)

        baseline = self.data.get_baseline(code) or 0
        baseline_text = f"{baseline:,}" if baseline else "-"
        values = (code, name, f"{price:,}", baseline_text, time_str)
        for col, value in enumerate(values):
            item = self.realtime_table.item(row, col)
            if item is None:
                self.realtime_table.setItem(row, col, QTableWidgetItem(value))
            elif item.text() != value:
                item.setText(value)

    def update_realtime_label(self, code, name, price):
        now = datetime.now().strftime("%H:%M:%S")
        baseline = self.data.get_baseline(code) or 0
        baseline_text = f"{baseline:,}원" if baseline else "-"
        self.label_realtime.setText(
            f"[실시간] {code} {name} {price:,}원 기준가 {baseline_text} ({now})"
        )
        self.label_processing.setText(
            f"{code}  {name}  {price:,}원  기준가 {baseline_text}  {now}"
        )
        self.apply_realtime_update(code, name, price, now)

    def add_or_update_breakout_row(self, code, name, price, time_str):
        row = self.breakout_rows.get(code)
        if row is None:
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.breakout_rows[code] = row
            values = (code, name, str(price), time_str)
        else:
            old_time = self.table.item(row, 3).text() if self.table.item(row, 3) else time_str
            values = (code, name, str(price), old_time)

        for col, value in enumerate(values):
            item = self.table.item(row, col)
            if item is None:
                self.table.setItem(row, col, QTableWidgetItem(value))
            elif item.text() != value:
                item.setText(value)
        self.mark_breakout_dirty()

    def mark_breakout_dirty(self):
        self.breakout_dirty = True
        if not self.breakout_save_timer.isActive():
            self.breakout_save_timer.start(1500)

    def flush_breakout_file(self):
        if self.breakout_dirty:
            self.save_breakout_file()

    def save_breakout_file(self):
        if not self.breakout_dirty:
            return
        try:
            fd, tmp_path = tempfile.mkstemp(
                dir=os.path.dirname(self.breakout_file) or ".", suffix=".tmp"
            )
            os.close(fd)
            with open(tmp_path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["종목코드", "종목명", "현재가", "기준가격", "돌파시간", "저장시간"])
                saved_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                for row in range(self.table.rowCount()):
                    code_item = self.table.item(row, 0)
                    name_item = self.table.item(row, 1)
                    price_item = self.table.item(row, 2)
                    time_item = self.table.item(row, 3)
                    code = code_item.text() if code_item else ""
                    baseline = self.data.get_baseline(code) or ""
                    writer.writerow([
                        code,
                        name_item.text() if name_item else "",
                        price_item.text() if price_item else "",
                        f"{baseline:.2f}" if isinstance(baseline, (int, float)) else baseline,
                        time_item.text() if time_item else "",
                        saved_at,
                    ])
            os.replace(tmp_path, self.breakout_file)
            self.breakout_dirty = False
        except Exception as e:
            logger.error("돌파 리스트 파일 저장 실패: %s", e)

    def on_realtime_row_doubleclicked(self, row, col):
        code_item = self.realtime_table.item(row, 0)
        code = code_item.text() if code_item else ""
        self.show_detail_dialog(code)

    def on_main_row_doubleclicked(self, row, col):
        code_item = self.table.item(row, 0)
        code = code_item.text() if code_item else ""
        self.show_detail_dialog(code)

    def show_detail_dialog(self, code):
        name = self.kiwoom.names.get(code, "") if self.kiwoom else ""
        status = self.detector.detect(code)
        prev = self.data.prev_day.get(code, {})
        current = self.data.current_price.get(code, 0)
        minute_hist = list(self.data.recent_ticks.get(code, []))
        baseline = status.get("기준라인")

        dlg = QDialog(self)
        dlg.setWindowTitle(f"상세: {code} {name}")
        dlg.resize(600, 400)

        v = QVBoxLayout()

        info = QTextEdit()
        info.setReadOnly(True)
        info_txt = f"종목코드: {code}\n종목명: {name}\n현재가: {current}\n"
        if baseline is not None:
            info_txt += (
                f"기준선: {baseline:.2f}\n"
                f"기준선 위 여부(cross): {status['cross']}\n"
                f"돌파 기록: {status['breakout_recorded']} "
                f"({status['breakout_time']})\n"
            )
        if prev:
            info_txt += (
                f"전일 고가: {prev.get('high', '')}  "
                f"전일 저가: {prev.get('low', '')}  "
                f"전일 종가: {prev.get('close', '')}\n"
                f"전일 거래량: {prev.get('volume', 0):,}  "
                f"전일 거래대금: {prev.get('amount', 0):,}  "
                f"전체주식수: {prev.get('shares', 0):,}\n"
                f"시가총액: {prev.get('market_cap', 0):,}\n"
            )
        info_txt += f"최근 체결 틱 수: {len(minute_hist)}\n"
        info.setPlainText(info_txt)
        v.addWidget(info)

        if MATPLOTLIB_AVAILABLE:
            _configure_mpl_font()
            fig = Figure(figsize=(5, 2))
            canvas = FigureCanvas(fig)
            ax = fig.subplots()
            x = list(range(-len(minute_hist), 0))
            if minute_hist:
                ax.plot(x, minute_hist, marker="o", label="recent")
            if baseline:
                ax.hlines(
                    baseline, x[0] if x else -1, 0,
                    colors="red", linestyles="solid", label="baseline",
                )
            if prev and prev.get("close"):
                ax.hlines(
                    prev.get("close"), x[0] if x else -1, 0,
                    colors="gray", linestyles="dashed", label="prev_close",
                )
            ax.set_title("간단 차트")
            ax.legend()
            v.addWidget(canvas)

        recent_table = QTableWidget()
        recent_table.setColumnCount(2)
        recent_table.setHorizontalHeaderLabels(["시간", "가격"])
        recent_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)

        now_str = datetime.now().strftime("%H:%M:%S")
        for i, val in enumerate(reversed(minute_hist)):
            recent_table.insertRow(i)
            recent_table.setItem(i, 0, QTableWidgetItem(now_str))
            recent_table.setItem(i, 1, QTableWidgetItem(str(val)))

        v.addWidget(recent_table)

        h = QHBoxLayout()
        btn_naver = QPushButton("네이버")
        btn_naver.clicked.connect(
            lambda: webbrowser.open(f"https://finance.naver.com/item/main.nhn?code={code}")
        )
        h.addWidget(btn_naver)

        btn_google = QPushButton("Google")
        btn_google.clicked.connect(
            lambda: webbrowser.open(f"https://www.google.com/finance/quote/{code}:KRX")
        )
        h.addWidget(btn_google)

        btn_tv = QPushButton("TradingView")
        btn_tv.clicked.connect(
            lambda: webbrowser.open(f"https://www.tradingview.com/symbols/KRX-{code}/")
        )
        h.addWidget(btn_tv)

        btn_order = QPushButton("웹 주문")

        def on_order():
            order_app = os.environ.get("ORDER_APP", "")
            if order_app and os.path.exists(order_app):
                try:
                    os.startfile(order_app)
                except OSError:
                    webbrowser.open(f"https://finance.naver.com/item/main.nhn?code={code}")
            else:
                webbrowser.open(f"https://finance.naver.com/item/main.nhn?code={code}")

        btn_order.clicked.connect(on_order)
        h.addWidget(btn_order)

        btn_close = QPushButton("닫기")
        btn_close.clicked.connect(dlg.accept)
        h.addWidget(btn_close)

        v.addLayout(h)
        dlg.setLayout(v)
        dlg.exec_()

    def scan_breakouts(self):
        """읽기 전용 스캔 — check_breakout 상태를 변경하지 않음."""
        results = []
        for code in self.kiwoom.codes:
            status = self.detector.detect(code)
            if status["breakout_recorded"]:
                results.append({
                    "code": code,
                    "name": self.kiwoom.names.get(code, ""),
                    "price": status["today_price"],
                    "time": status["breakout_time"],
                })

        self.update_table(results)

        if results:
            msg = "\n".join(
                f"{r['code']} {r['name']} / {r['price']} / {r['time']}" for r in results
            )
            QMessageBox.information(self, "기준선 상향 돌파 발생", msg)

    def update_table(self, rows):
        self.table.setRowCount(len(rows))
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["종목코드", "종목명", "현재가", "돌파시간"])

        for r, row in enumerate(rows):
            self.table.setItem(r, 0, QTableWidgetItem(row["code"]))
            self.table.setItem(r, 1, QTableWidgetItem(row["name"]))
            self.table.setItem(r, 2, QTableWidgetItem(str(row["price"])))
            self.table.setItem(r, 3, QTableWidgetItem(row["time"]))

        self.table.resizeColumnsToContents()


########################################################
# 실행부
########################################################
if __name__ == "__main__":
    app = QApplication(sys.argv)
    data_manager = DataManager()

    gui = ScannerGUI(None, data_manager)

    def start_kiwoom():
        kiwoom = Kiwoom(data_manager, parent=gui)
        kiwoom.gui = gui
        gui.kiwoom = kiwoom

    QTimer.singleShot(100, start_kiwoom)
    sys.exit(app.exec_())
