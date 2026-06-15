import csv
import json
import os
import sys
from datetime import datetime
from collections import deque
from typing import Dict, Any, List, Optional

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


########################################################
# 안전한 숫자 변환
########################################################
def safe_int(value):
    value = str(value).strip()
    if value in ("", "0", "-"):
        return 0
    try:
        return abs(int(value))
    except:
        return 0


########################################################
# Data Manager
########################################################
class DataManager:
    MAX_PREVDAY_CACHE_BYTES = 50 * 1024 * 1024

    def __init__(self):
        self.prev_day = {}
        self.prev_day_history = {}
        self.baseline = {}
        self.minute5 = {}
        self.current_price = {}
        self.breakout_time = {}
        # 기준선 아래에 있었던 적이 있는지 기록
        self.was_below_baseline = {}

    def set_prev_day(self, code, high, low, close, date=None):
        row = {"high": high, "low": low, "close": close}
        if date:
            row["date"] = date
        self.prev_day[code] = row
        self.baseline[code] = (low + high + close) / 3 + (high - low)
        # 초기 상태 설정: 전일 종가가 기준선보다 낮았다면 돌파 대기 대상으로 마킹
        if close < self.baseline[code]:
            self.was_below_baseline[code] = True

    def add_prev_day_rows(self, code, rows, today_str=None):
        if not rows:
            return

        # 당일 데이터(today_str)를 제외한 가장 최근의 과거 데이터를 찾음
        r = None
        for row in rows:
            if today_str and row.get('date') >= today_str:
                continue
            r = row
            break
        
        if r is None: r = rows[0] # 예외 상황 대비

        high = r.get('high', 0)
        low = r.get('low', 0)
        close = r.get('close', 0)
        self.prev_day[code] = {
            "date": r.get("date", ""),
            "high": high,
            "low": low,
            "close": close
        }
        self.baseline[code] = (low + high + close) / 3 + (high - low)
        
        # HTS 수식과 비교 검증을 위한 로그 (필요 시 주석 해제하여 사용)
        # print(f"[DEBUG] {code} 기준선 계산: (H:{high} + L:{low} + C:{close})/3 + (H-L) = {self.baseline[code]:.2f}")

        if close < self.baseline[code]:
            self.was_below_baseline[code] = True

    def update_5min(self, code, price):
        self.current_price[code] = price
        if code not in self.minute5:
            self.minute5[code] = deque(maxlen=2)
        self.minute5[code].append(price)

    # 기준선 돌파 체크 (해결책 1번)
    def check_breakout(self, code, price):
        baseline = self.baseline.get(code, None)
        if baseline is None or price <= 0:
            return False

        # 기준선 아래에 있다가 위로 올라오는 순간만 돌파 이벤트로 처리한다.
        if price > baseline:
            if self.was_below_baseline.get(code, False):
                self.was_below_baseline[code] = False
                if code not in self.breakout_time:
                    self.breakout_time[code] = datetime.now().strftime("%H:%M:%S")
                return True
        else:
            # 기준선 이하로 내려가면 다시 '돌파 가능' 상태로 설정
            self.was_below_baseline[code] = True
            
        return False

    def load_prevday_file(self, filename, today_str=None):
        if not os.path.exists(filename):
            return {}

        file_size = os.path.getsize(filename)
        if file_size > self.MAX_PREVDAY_CACHE_BYTES:
            print(
                f"[INFO] 전일 캐시 파일이 너무 큽니다({file_size:,} bytes). "
                "메모리 보호를 위해 재수집합니다."
            )
            return {}

        try:
            with open(filename, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (MemoryError, json.JSONDecodeError, OSError) as e:
            print(f"[INFO] 전일 캐시 파일 로드 실패({e}). 재수집합니다.")
            return {}

        # Check if the loaded data is for today
        if data.get("date") != today_str:
            print(f"[INFO] 이전 캐시 데이터({data.get('date')})가 오늘({today_str})과 달라 재수집합니다.")
            return {} # Return empty to trigger re-collection

        self.prev_day = data.get("prev_day", {})
        self.baseline = data.get("baseline", {})
        self.prev_day_history = {}

        # compact 캐시에는 전일 OHLC만 저장한다. 기준선은 파일 값보다 OHLC 기준 재계산을 우선한다.
        for code, row in self.prev_day.items():
            high = row.get("high", 0)
            low = row.get("low", 0)
            close = row.get("close", 0)
            self.baseline[code] = (low + high + close) / 3 + (high - low)
            if close < self.baseline[code]:
                self.was_below_baseline[code] = True

        return data.get("names", {})

    def save_prevday_file(self, filename, names):
        today_str = datetime.now().strftime("%Y%m%d")
        data = {
            "date": today_str,
            "prev_day": self.prev_day,
            "baseline": self.baseline,
            "names": names
        }
        try:
            with open(filename, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        except Exception as e:
            print(f"[ERROR] prevday 파일 저장 실패: {e}")

    def save_close_snapshot(self, filename):
        data = {
            "current_price": self.current_price,
            "saved_at": datetime.now().isoformat()
        }
        try:
            with open(filename, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False)
        except Exception:
            pass

    def load_close_snapshot(self, filename):
        try:
            with open(filename, 'r', encoding='utf-8') as f:
                data = json.load(f)
            snap = data.get('current_price', {})
            for code, price in snap.items():
                if self.current_price.get(code, 0) == 0:
                    self.current_price[code] = price
        except Exception:
            pass


########################################################
# Kiwoom API Wrapper
########################################################
class Kiwoom(QAxWidget):
    DEBUG = False  # 성능 위해 기본 False
    INCLUDE_QUOTE_REALTIME = False  # 호가 실시간은 이벤트 폭주 원인이 되므로 기본 비활성화

    def __init__(self, data_manager, parent=None):
        super().__init__(parent)
        self.setControl("KHOPENAPI.KHOpenAPICtrl.1")
        self.data = data_manager

        self._set_signal_slots()
        self.login()

        self.tr_queue = deque()
        self.is_tr_running = False
        self.codes = []
        self.names = {}

        self.tr_total = 0
        self.tr_count = 0

        self.gui = None
        self.real_started = False
        self.real_registered = False

        self.current_code = None
        self.current_screen_no = None

        self._temp_prev_rows = {}

        self.outside_price_queue = deque()
        self.outside_price_mode = False
        self.price_total = 0
        self.price_count = 0
        self.collecting_prevday = False
        self.prevday_page = 0
        self.prevday_current_code = None
        self.prevday_loaded = False
        self.prevday_exists = False

        self.today = datetime.now().strftime("%Y%m%d")
        self.base_dir = os.path.dirname(os.path.abspath(__file__))
        self.prevday_file = os.path.join(self.base_dir, f"prevday_{self.today}.json")
        self.close_snapshot_file = os.path.join(self.base_dir, f"close_snapshot_{self.today}.json")
        self.snapshot_saved = False

        self.close_timer = QTimer()
        self.close_timer.timeout.connect(self._check_market_close)
        self.close_timer.start(60000)

        self.outside_price_poll_interval = 30000
        self.outside_price_poll_timer = QTimer()
        self.outside_price_poll_timer.timeout.connect(self._outside_price_poll_tick)

    def _set_signal_slots(self):
        self.OnEventConnect.connect(self._event_connect)
        self.OnReceiveTrData.connect(self._receive_tr_data)
        self.OnReceiveRealData.connect(self._receive_real_data)

    def login(self):
        self.dynamicCall("CommConnect()")

    def _event_connect(self, err_code):
        if err_code == 0:
            self.load_codes()

    ########################################################
    # 종목코드 + 종목명
    ########################################################
    def load_codes(self):
        kospi = self.dynamicCall("GetCodeListByMarket(QString)", "0").split(';')
        kosdaq = self.dynamicCall("GetCodeListByMarket(QString)", "10").split(';')
        self.codes = [c for c in kospi + kosdaq if c]

        for code in self.codes:
            name = self.dynamicCall("GetMasterCodeName(QString)", code)
            self.names[code] = name

        # self.prevday_exists = os.path.exists(self.prevday_file) # DataManager handles existence and date check
        loaded_names = self.data.load_prevday_file(self.prevday_file, self.today)
        if loaded_names:
            self.names.update(loaded_names)
            self.prevday_loaded = True
            self.prevday_exists = True # Indicate that valid prevday data was loaded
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

    ########################################################
    # TR 큐 처리
    ########################################################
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
        if self.is_tr_running or not self.tr_queue:
            if (not self.real_started and
                self.tr_count == self.tr_total and
                self.tr_total > 0):
                self.data.save_prevday_file(self.prevday_file, self.names)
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
            return

        tr, code = self.tr_queue.popleft()
        self.is_tr_running = True
        if self.gui:
            self.gui.label_progress.setText(
                f"전일 데이터 수집: {code} ({self.tr_total - len(self.tr_queue)}/{self.tr_total})"
            )

        if tr == "opt10081":
            self.request_daily(code)

    def request_daily(self, code):
        today = self.today
        self.dynamicCall("SetRealRemove(QString, QString)", "ALL", code)

        screen_no = str(1000 + (self.tr_count % 80))
        self.current_code = code
        self.prevday_current_code = code
        self.prevday_page = 1
        self.current_screen_no = screen_no

        self.dynamicCall("SetInputValue(QString, QString)", "종목코드", code)
        self.dynamicCall("SetInputValue(QString, QString)", "기준일자", today)
        self.dynamicCall("SetInputValue(QString, QString)", "수정주가구분", "1")
        self.dynamicCall("CommRqData(QString, QString, int, QString)",
                         "일봉요청", "opt10081", 0, screen_no)

        if self.gui:
            current_index = self.tr_total - len(self.tr_queue)
            self.gui.label_progress.setText(
                f"전일 데이터 수집: {code} page {self.prevday_page} ({current_index}/{self.tr_total})"
            )

    def is_market_open(self):
        now = datetime.now()
        return ((now.hour > 9 or (now.hour == 9 and now.minute >= 0)) and
                (now.hour < 15 or (now.hour == 15 and now.minute <= 30)))

    ########################################################
    # 장외 현재가 조회
    ########################################################
    def request_outside_hours_prices(self):
        if (getattr(self, 'is_tr_running', False) or
            getattr(self, 'collecting_prevday', False) or
            (hasattr(self, 'tr_queue') and self.tr_queue)):
            QTimer.singleShot(2000, self.request_outside_hours_prices)
            return

        self.outside_price_queue = deque(self.codes)
        self.outside_price_mode = True
        self.price_total = len(self.outside_price_queue)
        self.price_count = 0
        if self.gui:
            self.gui.label_realtime.setText("[시간외] 현재가 조회 중…")
        self.process_price_queue()

    def process_price_queue(self):
        if self.is_tr_running or (hasattr(self, 'tr_queue') and self.tr_queue):
            return
        if not self.outside_price_queue:
            if self.outside_price_mode:
                self.outside_price_mode = False
                if self.is_market_open():
                    self.start_real()
                else:
                    if not self.outside_price_poll_timer.isActive():
                        self.outside_price_poll_timer.start(self.outside_price_poll_interval)
            return

        code = self.outside_price_queue.popleft()
        self.is_tr_running = True
        self.request_current_price(code)

    def request_current_price(self, code):
        self.dynamicCall("SetRealRemove(QString, QString)", "ALL", code)
        screen_no = str(9000 + (hash(code) % 80))  # TR 카운터와 분리
        self.current_code = code
        self.current_screen_no = screen_no

        self.dynamicCall("SetInputValue(QString, QString)", "종목코드", code)
        ret = self.dynamicCall("CommRqData(QString, QString, int, QString)",
                               "현재가조회", "opt10001", 0, screen_no)
        if ret != 0:
            print(f"[WARN] 현재가조회 요청 실패: {code}, ret={ret}")
            self.is_tr_running = False
            self.current_code = None
            self.current_screen_no = None
            QTimer.singleShot(350, self.process_price_queue)

    def _outside_price_poll_tick(self):
        if self.is_market_open():
            self.outside_price_poll_timer.stop()
            self.start_real()
            return
        if self.outside_price_mode or self.is_tr_running or (hasattr(self, 'tr_queue') and self.tr_queue):
            return
        self.request_outside_hours_prices()

    def _check_market_close(self):
        now = datetime.now()
        try:
            if (now.hour > 15) or (now.hour == 15 and now.minute >= 30):
                if not getattr(self, 'snapshot_saved', False):
                    try:
                        self.data.save_close_snapshot(self.close_snapshot_file)
                        self.snapshot_saved = True
                    except Exception:
                        pass
        except Exception:
            pass

    ########################################################
    # TR 응답 처리
    ########################################################
    def _receive_tr_data(self, screen_no, rqname, trcode, recordname,
                         prev_next, data_len, err_code, msg1, msg2):

        if rqname == "일봉요청":
            code = self.dynamicCall(
                "GetCommData(QString, QString, int, QString)",
                trcode, rqname, 0, "종목코드"
            ).strip()

            repeat_cnt = int(self.dynamicCall(
                "GetRepeatCnt(QString, QString)", trcode, rqname
            ) or 0)

            rows = []
            for i in range(repeat_cnt):
                date = self.dynamicCall(
                    "GetCommData(QString, QString, int, QString)",
                    trcode, rqname, i, "일자"
                ).strip()
                high = safe_int(self.dynamicCall(
                    "GetCommData(QString, QString, int, QString)",
                    trcode, rqname, i, "고가"
                ))
                low = safe_int(self.dynamicCall(
                    "GetCommData(QString, QString, int, QString)",
                    trcode, rqname, i, "저가"
                ))
                close = safe_int(self.dynamicCall(
                    "GetCommData(QString, QString, int, QString)",
                    trcode, rqname, i, "현재가"
                ))
                rows.append({"date": date, "high": high, "low": low, "close": close})

            if code not in self._temp_prev_rows:
                self._temp_prev_rows[code] = []
            self._temp_prev_rows[code].extend(rows)

            if prev_next == "2":
                # 추가 페이지는 무시 (성능)
                pass

            accumulated = self._temp_prev_rows.pop(code, [])
            seen = set()
            uniq = []
            for r in accumulated:
                key = (r.get('date'), r.get('close'))
                if key in seen:
                    continue
                seen.add(key)
                uniq.append(r)
            self.data.add_prev_day_rows(code, uniq, self.today)
            self.tr_count += 1

        elif rqname == "현재가조회":
            code = self.dynamicCall(
                "GetCommData(QString, QString, int, QString)",
                trcode, rqname, 0, "종목코드"
            ).strip()
            price = safe_int(self.dynamicCall(
                "GetCommData(QString, QString, int, QString)",
                trcode, rqname, 0, "현재가"
            ))
            # 현재가 조회로 표시되는 가격도 기준선보다 높으면 돌파 목록에 반영한다.
            self.data.current_price[code] = price
            if self.gui:
                try:
                    self.gui.update_realtime_label(code, self.names.get(code, ""), price)
                    if self.data.check_breakout(code, price):
                        self.gui.queue_breakout(code, self.names.get(code, ""), price)
                except Exception:
                    pass
            self.is_tr_running = False
            self.price_count += 1
            self.current_code = None
            self.current_screen_no = None
            QTimer.singleShot(350, self.process_price_queue)
            return

        if self.gui:
            self.gui.update_progress(self.tr_count, self.tr_total)

        self.is_tr_running = False
        self.current_code = None
        self.current_screen_no = None
        QTimer.singleShot(350, self.process_tr_queue)

    ########################################################
    # 실시간 등록
    ########################################################
    def start_real(self):
        if self.real_registered:
            return

        if not getattr(self, 'prevday_exists', False):
            if (getattr(self, 'tr_total', 0) > 0 and
                getattr(self, 'tr_count', 0) < getattr(self, 'tr_total', 0)):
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
                screen_no_trade, code_list, "10", "0"
            )
            if self.INCLUDE_QUOTE_REALTIME:
                self.dynamicCall(
                    "SetRealReg(QString, QString, QString, QString)",
                    screen_no_quote, code_list, "10;11;12;13;16;17", "0"
                )

        if self.gui:
            mode = "체결+호가" if self.INCLUDE_QUOTE_REALTIME else "체결"
            self.gui.label_realtime.setText(f"실시간 데이터 수신 시작됨 ({mode})")

    ########################################################
    # 실시간 체결 데이터
    ########################################################
    def _receive_real_data(self, code, real_type, real_data):
        if not self.real_started:
            return

        if real_type == "주식체결":
            price = safe_int(self.dynamicCall("GetCommRealData(QString, int)", code, 10))
            # 5분 버퍼 업데이트
            self.data.update_5min(code, price)

            if self.gui:
                name = self.names.get(code, "")
                # 실시간 테이블 업데이트는 큐에 쌓고
                self.gui.queue_realtime_update(code, name, price)
                # 새 돌파 로직으로 체크
                if self.data.check_breakout(code, price):
                    self.gui.queue_breakout(code, name, price)

        elif real_type == "주식호가":
            price = safe_int(self.dynamicCall("GetCommRealData(QString, int)", code, 10))
            if price <= 0:
                return
            if self.data.current_price.get(code, 0) == 0:
                self.data.update_5min(code, price)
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
        self.breakout_file = os.path.join(base_dir, f"breakout_v3_{today}.csv")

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
        except Exception:
            pass

        # 성능을 위해 정렬 비활성화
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

        self.setWindowTitle("기준선 상향 돌파 스캐너 Version3 (지연 개선)")
        self.resize(800, 600)

        # 더블클릭 핸들러는 한 번만 연결
        self.realtime_table.cellDoubleClicked.connect(self.on_realtime_row_doubleclicked)
        self.table.cellDoubleClicked.connect(self.on_main_row_doubleclicked)

        self.show()

    ########################################################
    # 진행률
    ########################################################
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

    ########################################################
    # 실시간 큐
    ########################################################
    def queue_realtime_update(self, code, name, price):
        self.pending_realtime[code] = (name, price)

    def queue_breakout(self, code, name, price):
        time_str = self.data.breakout_time.get(code) or datetime.now().strftime("%H:%M:%S")
        self.pending_breakouts[code] = (name, price, time_str)

    def flush_realtime_updates(self):
        if not self.pending_realtime and not self.pending_breakouts:
            return

        # 실시간 체결/호가 업데이트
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
                baseline = self.data.baseline.get(last_code, 0)
                baseline_text = f"{baseline:,}원" if baseline else "-"
                self.label_realtime.setText(
                    f"[실시간] {last_code} {last_name} {last_price:,}원 기준가 {baseline_text} ({last_time})"
                )
                try:
                    self.label_processing.setText(
                        f"{last_code}  {last_name}  {last_price:,}원  기준가 {baseline_text}  {last_time}"
                    )
                except Exception:
                    pass

        # 기준선 돌파 종목 즉시 반영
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

        baseline = self.data.baseline.get(code, 0)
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
        baseline = self.data.baseline.get(code, 0)
        baseline_text = f"{baseline:,}원" if baseline else "-"
        self.label_realtime.setText(
            f"[실시간] {code} {name} {price:,}원 기준가 {baseline_text} ({now})"
        )
        try:
            self.label_processing.setText(
                f"{code}  {name}  {price:,}원  기준가 {baseline_text}  {now}"
            )
        except Exception:
            pass
        try:
            self.apply_realtime_update(code, name, price, now)
        except Exception:
            pass

    ########################################################
    # 기준선 돌파 테이블
    ########################################################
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
            with open(self.breakout_file, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["종목코드", "종목명", "현재가", "기준가격", "돌파시간", "저장시간"])
                saved_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                for row in range(self.table.rowCount()):
                    code_item = self.table.item(row, 0)
                    name_item = self.table.item(row, 1)
                    price_item = self.table.item(row, 2)
                    time_item = self.table.item(row, 3)
                    code = code_item.text() if code_item else ""
                    baseline = self.data.baseline.get(code, "")
                    writer.writerow([
                        code,
                        name_item.text() if name_item else "",
                        price_item.text() if price_item else "",
                        f"{baseline:.2f}" if isinstance(baseline, (int, float)) else baseline,
                        time_item.text() if time_item else "",
                        saved_at
                    ])
            self.breakout_dirty = False
        except Exception as e:
            print(f"[ERROR] 돌파 리스트 파일 저장 실패: {e}")

    ########################################################
    # 더블클릭 상세
    ########################################################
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
        prev = self.data.prev_day.get(code, {})
        current = self.data.current_price.get(code, 0)
        minute_hist = list(self.data.minute5.get(code, []))

        dlg = QDialog(self)
        dlg.setWindowTitle(f"상세: {code} {name}")
        dlg.resize(600, 400)

        v = QVBoxLayout()

        info = QTextEdit()
        info.setReadOnly(True)
        info_txt = f"종목코드: {code}\n종목명: {name}\n현재가: {current}\n"
        if prev:
            info_txt += (
                f"전일 고가: {prev.get('high', '')}  "
                f"전일 저가: {prev.get('low', '')}  "
                f"전일 종가: {prev.get('close', '')}\n"
            )
        info_txt += f"최근 체결(개수): {len(minute_hist)}\n"
        info.setPlainText(info_txt)
        v.addWidget(info)

        if MATPLOTLIB_AVAILABLE:
            # Matplotlib 한글 폰트 설정
            available_fonts = {font.name for font in fm.fontManager.ttflist}
            for f in ["Malgun Gothic", "AppleGothic", "NanumGothic", "Arial Unicode MS"]:
                if f in available_fonts:
                    mpl.rcParams["font.family"] = f
                    break
            mpl.rcParams["axes.unicode_minus"] = False

            fig = Figure(figsize=(5, 2))
            canvas = FigureCanvas(fig)
            ax = fig.subplots()
            x = list(range(-len(minute_hist), 0))
            if minute_hist:
                ax.plot(x, minute_hist, marker='o', label='recent')
            if prev and prev.get('close'):
                ax.hlines(prev.get('close'),
                          x[0] if x else -1, 0,
                          colors='gray', linestyles='dashed',
                          label='prev_close')
            ax.set_title('간단 차트')
            ax.legend()
            v.addWidget(canvas)

        recent_table = QTableWidget()
        recent_table.setColumnCount(2)
        recent_table.setHorizontalHeaderLabels(['시간', '가격'])
        recent_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)

        now_str = datetime.now().strftime('%H:%M:%S')
        for i, val in enumerate(reversed(minute_hist)):
            recent_table.insertRow(i)
            recent_table.setItem(i, 0, QTableWidgetItem(now_str))
            recent_table.setItem(i, 1, QTableWidgetItem(str(val)))

        v.addWidget(recent_table)

        h = QHBoxLayout()
        btn_naver = QPushButton('네이버')
        btn_naver.clicked.connect(
            lambda: webbrowser.open(f'https://finance.naver.com/item/main.nhn?code={code}')
        )
        h.addWidget(btn_naver)

        btn_google = QPushButton('Google')
        btn_google.clicked.connect(
            lambda: webbrowser.open(f'https://www.google.com/finance/quote/{code}:KRX')
        )
        h.addWidget(btn_google)

        btn_tv = QPushButton('TradingView')
        btn_tv.clicked.connect(
            lambda: webbrowser.open(f'https://www.tradingview.com/symbols/KRX-{code}/')
        )
        h.addWidget(btn_tv)

        btn_order = QPushButton('웹 주문')

        def on_order():
            order_app = os.environ.get('ORDER_APP', '')
            if order_app and os.path.exists(order_app):
                try:
                    os.startfile(order_app)
                except Exception:
                    webbrowser.open(f'https://finance.naver.com/item/main.nhn?code={code}')
            else:
                webbrowser.open(f'https://finance.naver.com/item/main.nhn?code={code}')

        btn_order.clicked.connect(on_order)
        h.addWidget(btn_order)

        btn_close = QPushButton('닫기')
        btn_close.clicked.connect(dlg.accept)
        h.addWidget(btn_close)

        v.addLayout(h)
        dlg.setLayout(v)
        dlg.exec_()

    ########################################################
    # (옵션) 전체 스캔
    ########################################################
    def scan_breakouts(self):
        results = []
        for code in self.kiwoom.codes:
            price = self.data.current_price.get(code, 0)
            if self.data.check_breakout(code, price):
                row = {
                    "code": code,
                    "name": self.kiwoom.names.get(code, ""),
                    "price": price,
                    "time": self.data.breakout_time.get(code, "")
                }
                results.append(row)

        self.update_table(results)

        if results:
            msg = "\n".join(
                [f"{r['code']} {r['name']} / {r['price']} / {r['time']}" for r in results]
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


# =============================
# Detect Cross & Lineup Class
# =============================

class CrossDetector:
    def __init__(self, data_manager: DataManager):
        self.dm = data_manager

    def detect(self, code: str) -> Dict[str, Any]:
        prev_ohlc = self.dm.prev_day.get(code)
        today_price = self.dm.current_price.get(code, 0)

        if not prev_ohlc or today_price <= 0:
            return {"code": code, "cross": False, "lineup": False}

        prev_high = prev_ohlc.get("high")
        prev_low = prev_ohlc.get("low")
        prev_close = prev_ohlc.get("close")

        if None in (prev_high, prev_low, prev_close):
            return {"code": code, "cross": False, "lineup": False}
        # -----------------------------
        # ① 기준라인 계산
        # -----------------------------
        기준라인 = ((prev_high + prev_low + prev_close) / 3) + (prev_high - prev_low)

        # -----------------------------
        # ② 현재가가 기준라인보다 0.1% 이상 높은지 체크
        # -----------------------------
        cross = today_price > (기준라인 * 1.001)

        # -----------------------------
        # ③ 라인업 조건 = cross 그대로 사용
        # -----------------------------
        lineup = cross

        return {
            "code": code,
            "prev_high": prev_high,
            "prev_low": prev_low,
            "prev_close": prev_close,
            "today_price": today_price,
            "기준라인": 기준라인,
            "cross": cross,
            "lineup": lineup,
        }
    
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
    app.exec_()
