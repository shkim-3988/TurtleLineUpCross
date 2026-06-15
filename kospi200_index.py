import sys
import csv
from PyQt5.QtWidgets import QApplication
from PyQt5.QAxContainer import QAxWidget
from PyQt5.QtCore import QEventLoop


class Kiwoom(QAxWidget):
    def __init__(self):
        super().__init__()
        self.setControl("KHOPENAPI.KHOpenAPICtrl.1")

        self.event_loop = None
        self.next = False

        self.OnEventConnect.connect(self._on_login)
        self.OnReceiveTrData.connect(self._on_tr_data)

    def login(self):
        self.CommConnect()
        self.event_loop = QEventLoop()
        self.event_loop.exec_()

    def _on_login(self, err_code):
        print("로그인 완료:", err_code)
        if self.event_loop and self.event_loop.isRunning():
            self.event_loop.quit()

    def set_input(self, name, value):
        self.SetInputValue(name, value)

    def request_tr(self, rqname, trcode, next, screen_no):
        self.CommRqData(rqname, trcode, next, screen_no)
        self.event_loop = QEventLoop()
        self.event_loop.exec_()

    def _on_tr_data(self, screen_no, rqname, trcode, recordname, next, *args):
        self.next = (next == '2')
        if self.event_loop and self.event_loop.isRunning():
            self.event_loop.quit()


def get_near_month_futures_code(kiwoom):
    """
    선물 종목코드를 자동 조회하되, 실패 시 표준 연결선물 코드(0166000)를 강제 반환합니다.
    """
    try:
        codes_str = kiwoom.dynamicCall("GetFutureList()")
        if not codes_str:
            print("⚠ [안내] 키움 마스터에서 코드를 불러오지 못했습니다. 기본 코드로 대체합니다.")
            return "0166000"

        raw_codes = [c.strip() for c in codes_str.split(';') if c.strip()]
        a_codes = [c for c in raw_codes if c.upper().startswith('A')]

        if not a_codes:
            return "0166000"

        # 앞글자 A를 뗀 7자리 숫자로 변환하여 반환
        near_code = a_codes[0]
        if near_code.upper().startswith('A'):
            near_code = near_code[1:]
        
        return near_code
    except Exception:
        print("⚠ [안내] 예외가 발생하여 표준 코스피200 연결선물 코드(0166000)로 강제 지정합니다.")
        return "0166000"


def get_futures_oi(kiwoom, request_code):
    """
    선물 종목코드의 일자별 OI/거래량을 수집합니다. (안전성 강화 버전)
    """
    all_data = []
    next_flag = 0

    print(f"-> 최종 TR 요청 코드: {request_code}")

    while True:
        kiwoom.set_input("종목코드", request_code)
        kiwoom.set_input("시간구분", "1")  # 1: 일자별
        
        kiwoom.request_tr("선물OI", "OPT50002", next_flag, "0101")

        # [안전성 변경] 레코드명 대신 TR 코드를 넣거나 빈 문자열("")을 넣어야 오류가 없습니다.
        rows = kiwoom.GetRepeatCnt("OPT50002", "")

        if rows == 0:
            print("⚠ 수신된 데이터 행(Row)이 0개입니다. 루프를 종료합니다.")
            break

        for i in range(rows):
            # [안전성 변경] GetCommData 역시 레코드명 대신 빈 값을 주어 인식을 확실하게 합니다.
            date = kiwoom.GetCommData("OPT50002", "", i, "일자").strip()
            oi = kiwoom.GetCommData("OPT50002", "", i, "미결제약정").strip()
            vol = kiwoom.GetCommData("OPT50002", "", i, "거래량").strip()

            if date:
                try:
                    oi_val = int(oi.replace('-', '').replace('+', ''))
                    vol_val = int(vol.replace('-', '').replace('+', ''))
                    all_data.append((date, oi_val, vol_val))
                except ValueError:
                    continue

        if not kiwoom.next:
            break

        next_flag = 2
        print(f"현재까지 {len(all_data)}개 수집 완료, 다음 페이지 조회 중...")

    return all_data


def save_to_csv(code, data):
    filename = f"futures_OI_{code}.csv"

    with open(filename, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["일자", "미결제약정(OI)", "거래량"])

        for row in data:
            writer.writerow(row)

    print(f"CSV 저장 완료 → {filename}")


if __name__ == "__main__":
    app = QApplication(sys.argv)

    kiwoom = Kiwoom()
    print("키움 OpenAPI 로그인 시도 중...")
    kiwoom.login()

    try:
        # 1) 선물 종목코드 확보 (안전장치 탑재)
        futures_code = get_near_month_futures_code(kiwoom)
        print("결정된 선물 코드:", futures_code)

        # 2) 데이터 수집
        print("선물 OI 데이터 수집 시작…")
        data = get_futures_oi(kiwoom, futures_code)
        print(f"총 {len(data)}개 일자별 데이터 수집 완료")

        # 3) CSV 저장
        if data:
            save_to_csv(futures_code, data)
        else:
            print("❌ 수집된 데이터가 최종적으로 없어 CSV를 저장하지 않습니다.")
            
    except Exception as e:
        print(f"오류 발생: {e}")

    sys.exit(0)