import argparse
import csv
import json
import re
from pathlib import Path


def get_source_date(data, json_path):
    if data.get("date"):
        return str(data.get("date"))

    match = re.search(r"prevday_(\d{8})", Path(json_path).stem)
    if match:
        return match.group(1)

    return ""


def calc_baseline(row):
    high = row.get("high", "")
    low = row.get("low", "")
    close = row.get("close", "")
    if not all(isinstance(v, (int, float)) for v in (high, low, close)):
        return ""
    return (low + high + close) / 3 + (high - low)


def select_prevday_row(code, data, source_date):
    history = data.get("prev_day_history", {}).get(code)
    if isinstance(history, list) and history:
        for row in history:
            row_date = str(row.get("date", ""))
            if source_date and row_date >= source_date:
                continue
            return row
        return history[0]

    return data.get("prev_day", {}).get(code, {})


def write_prevday_csv(data, csv_path, json_path):
    prev_day = data.get("prev_day", {})
    baseline = data.get("baseline", {})
    names = data.get("names", {})
    source_date = get_source_date(data, json_path)

    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "기준일자", "전일일자", "종목코드", "종목명", 
            "전일고가", "전일저가", "전일종가", "기준가격",
            "전일거래량", "전일거래대금", "전체주식수", "시가총액"
        ])

        for code in sorted(prev_day):
            row = select_prevday_row(code, data, source_date)
            row_baseline = calc_baseline(row)
            if row_baseline == "":
                row_baseline = baseline.get(code, "")
            writer.writerow([
                source_date,
                row.get("date", ""),
                code,
                names.get(code, ""),
                row.get("high", ""),
                row.get("low", ""),
                row.get("close", ""),
                row_baseline,
                row.get("volume", 0),
                row.get("amount", 0),
                row.get("shares", 0),
                row.get("market_cap", 0),
            ])


def write_current_price_csv(data, csv_path):
    current_price = data.get("current_price", {})

    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["저장시간", "종목코드", "현재가"])

        for code in sorted(current_price):
            writer.writerow([
                data.get("saved_at", ""),
                code,
                current_price.get(code, ""),
            ])


def flatten_json(value, path=""):
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else str(key)
            yield from flatten_json(child, child_path)
        return

    if isinstance(value, list):
        for index, child in enumerate(value):
            child_path = f"{path}[{index}]"
            yield from flatten_json(child, child_path)
        return

    yield path, value


def write_flat_csv(data, csv_path):
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["key", "value"])
        for key, value in flatten_json(data):
            writer.writerow([key, value])


def json_to_csv(json_path, csv_path=None):
    json_path = Path(json_path)
    csv_path = Path(csv_path) if csv_path else json_path.with_suffix(".csv")

    with json_path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    if isinstance(data, dict) and "prev_day" in data:
        write_prevday_csv(data, csv_path, json_path)
    elif isinstance(data, dict) and "current_price" in data:
        write_current_price_csv(data, csv_path)
    else:
        write_flat_csv(data, csv_path)

    return csv_path


def select_json_file():
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        file_path = filedialog.askopenfilename(
            title="CSV로 변환할 JSON 파일 선택",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")]
        )
        root.destroy()
        if file_path:
            return file_path
    except Exception:
        pass

    file_path = input("CSV로 변환할 JSON 파일 경로를 입력하세요: ").strip().strip('"')
    return file_path


def select_output_file(default_path):
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        file_path = filedialog.asksaveasfilename(
            title="저장할 CSV 파일 선택",
            defaultextension=".csv",
            initialfile=Path(default_path).name,
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")]
        )
        root.destroy()
        if file_path:
            return file_path
    except Exception:
        pass

    file_path = input(f"저장할 CSV 파일 경로를 입력하세요 [{default_path}]: ").strip().strip('"')
    return file_path or str(default_path)


def main():
    parser = argparse.ArgumentParser(description="Convert JSON file to CSV.")
    parser.add_argument("json_file", nargs="?", help="Input JSON file path")
    parser.add_argument("-o", "--output", help="Output CSV file path. Default: input name with .csv")
    args = parser.parse_args()

    json_file = args.json_file or select_json_file()
    if not json_file:
        print("JSON 파일이 선택되지 않았습니다.")
        return

    output = args.output
    if not output and not args.json_file:
        output = select_output_file(Path(json_file).with_suffix(".csv"))

    csv_path = json_to_csv(json_file, output)
    print(f"CSV saved: {csv_path}")


if __name__ == "__main__":
    main()
