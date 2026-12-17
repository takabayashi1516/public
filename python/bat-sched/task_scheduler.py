#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
複数PC・複数タスク 自動実行スケジューラー
入力Excel（タスク一覧・デバイス一覧）を読み込み、
完了日・PC台数の指定に基づいてバッチ（タスクグループ）化およびPC割当を行い、
合計所要時間が均等になるようなスケジュールExcelを出力します。
"""

import argparse
import datetime
import math
import re
import sys
import unicodedata
from typing import Dict, List, Optional, Tuple

import openpyxl
from openpyxl.chart import BarChart, Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


def normalize_str(s: str) -> str:
    """全角英数・空白を半角に正規化し、前後空白を除去"""
    if s is None:
        return ""
    return unicodedata.normalize("NFKC", str(s)).strip()


def parse_duration_to_seconds(val) -> int:
    """所要時間文字列 (HH:MM:SS) や datetime.timedelta 等を秒数に変換"""
    if val is None:
        return 0
    if isinstance(val, datetime.timedelta):
        return int(val.total_seconds())
    if isinstance(val, datetime.time):
        return val.hour * 3600 + val.minute * 60 + val.second
    if isinstance(val, (int, float)):
        return int(round(val * 86400))

    s = normalize_str(val)
    m = re.match(r"^(\d+):(\d{1,2}):(\d{1,2})$", s)
    if m:
        h, m_, sec = map(int, m.groups())
        return h * 3600 + m_ * 60 + sec
    raise ValueError(f"所要時間の形式が不正です: {val} (例: 99:00:00)")


def format_seconds(seconds: int) -> str:
    """秒数を HH:MM:SS 形式に変換（24時間超対応）"""
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h}:{m:02d}:{s:02d}"


def load_input_excel(file_path: str) -> Tuple[List[Dict], Dict[str, int]]:
    """入力Excelからタスク一覧とデバイス一覧を読み込む"""
    wb = openpyxl.load_workbook(file_path, data_only=True)

    task_sheet_name = None
    dev_sheet_name = None
    for name in wb.sheetnames:
        norm_name = normalize_str(name)
        if "タスク" in norm_name:
            task_sheet_name = name
        elif "デバイス" in norm_name:
            dev_sheet_name = name

    if not task_sheet_name or not dev_sheet_name:
        raise ValueError(
            "入力Excelには「タスク一覧」と「デバイス一覧」のシートが必要です。"
        )

    ws_dev = wb[dev_sheet_name]
    devices: Dict[str, int] = {}
    for row in ws_dev.iter_rows(min_row=2, values_only=True):
        if not row or not row[0]:
            continue
        dev_name = normalize_str(row[0])
        count = int(row[1]) if row[1] is not None else 0
        devices[dev_name] = count

    ws_tasks = wb[task_sheet_name]
    tasks: List[Dict] = []
    for row in ws_tasks.iter_rows(min_row=2, values_only=True):
        if not row or not row[0]:
            continue
        task_name = normalize_str(row[0])
        raw_devs = normalize_str(row[1]) if row[1] else ""
        dev_list = [normalize_str(d) for d in re.split(r"[,、]", raw_devs) if d.strip()]
        continuous_str = normalize_str(row[2]) if len(row) > 2 else "可"
        is_continuous = continuous_str == "可"
        duration_sec = parse_duration_to_seconds(row[3] if len(row) > 3 else 0)

        tasks.append({
            "name": task_name,
            "devices": dev_list,
            "unique_devices": set(dev_list),
            "continuous": is_continuous,
            "duration_sec": duration_sec,
        })

    return tasks, devices


def simulate_assignment(
    tasks: List[Dict], num_pcs: int, devices: Dict[str, int]
) -> Tuple[List[Dict], List[Dict], int]:
    """
    指定されたPC台数（num_pcs）でLPT法による割当とバッチ化を行い、
    全PCの最大合計所要時間（最短終了時間までの所要秒数）を返す。
    """
    sorted_tasks = sorted(
        tasks,
        key=lambda t: (t["duration_sec"], len(t["unique_devices"])),
        reverse=True,
    )

    pc_buckets = [{"pc_id": f"PC{i+1}", "tasks": [], "total_sec": 0} for i in range(num_pcs)]

    for task in sorted_tasks:
        best_pc = min(pc_buckets, key=lambda p: p["total_sec"])
        best_pc["tasks"].append(task)
        best_pc["total_sec"] += task["duration_sec"]

    group_rows = []
    pc_rows = []
    makespan_sec = 0

    for pc in pc_buckets:
        pc_id = pc["pc_id"]
        pc_tasks = pc["tasks"]
        if pc["total_sec"] > makespan_sec:
            makespan_sec = pc["total_sec"]

        cont_tasks = [t for t in pc_tasks if t["continuous"]]
        non_cont_tasks = [t for t in pc_tasks if not t["continuous"]]

        batches: List[List[Dict]] = []

        if cont_tasks:
            current_batch: List[Dict] = []
            for t in cont_tasks:
                needed = set()
                for bt in current_batch:
                    needed.update(bt["unique_devices"])
                needed.update(t["unique_devices"])
                valid = all(devices.get(d, 0) >= 1 for d in needed)
                if valid or not current_batch:
                    current_batch.append(t)
                else:
                    batches.append(current_batch)
                    current_batch = [t]
            if current_batch:
                batches.append(current_batch)

        for nt in non_cont_tasks:
            placed = False
            for b in batches:
                if b and b[-1]["continuous"]:
                    b.append(nt)
                    placed = True
                    break
            if not placed:
                batches.append([nt])

        group_names = []
        for idx, batch in enumerate(batches, start=1):
            g_name = f"{pc_id}_{idx}"
            group_names.append(g_name)
            t_names = ",".join(t["name"] for t in batch)
            b_sec = sum(t["duration_sec"] for t in batch)
            b_devs = sorted(list({d for t in batch for d in t["unique_devices"]}))
            flags = ",".join("可" if t["continuous"] else "不可" for t in batch)

            group_rows.append({
                "group": g_name,
                "pc": pc_id,
                "tasks": t_names,
                "duration_sec": b_sec,
                "duration_str": format_seconds(b_sec),
                "devices": ",".join(b_devs),
                "flags": flags,
            })

        pc_rows.append({
            "pc": pc_id,
            "groups": ",".join(group_names) if group_names else "-",
            "total_sec": pc["total_sec"],
            "total_str": format_seconds(pc["total_sec"]),
        })

    return group_rows, pc_rows, makespan_sec


def resolve_pcs_and_validate(
    tasks: List[Dict],
    devices: Dict[str, int],
    num_pcs_arg: Optional[int],
    deadline_str: Optional[str],
    start_date_str: Optional[str],
) -> Tuple[int, Optional[int], Optional[datetime.datetime], datetime.datetime]:
    """
    完了日・PC台数の制約を検証し、エラーがあれば例外を送出する。
    PC台数のみ指定の場合は、最短終了時間を達成できる範囲で最小のPC台数を返す。
    """
    if not tasks:
        raise ValueError("エラー: タスク一覧が空です。")

    if start_date_str:
        start_dt = datetime.datetime.strptime(start_date_str, "%Y-%m-%d")
    else:
        now = datetime.datetime.now()
        start_dt = datetime.datetime(now.year, now.month, now.day)

    deadline_dt = None
    available_sec = None

    if deadline_str:
        deadline_dt = datetime.datetime.strptime(deadline_str, "%Y-%m-%d")
        available_sec = int((deadline_dt - start_dt).total_seconds()) + 86400
        if available_sec <= 0:
            raise ValueError(
                f"エラー: 完了日({deadline_str})が開始日({start_dt.strftime('%Y-%m-%d')})以前のため間に合いません。"
            )

        # 1. タスク単位で完了日に間に合わないタスクがあるかチェック
        over_tasks = [
            t for t in tasks if t["duration_sec"] > available_sec
        ]
        if over_tasks:
            details = "、".join(
                f"{t['name']}(所要:{format_seconds(t['duration_sec'])})"
                for t in over_tasks
            )
            raise ValueError(
                f"エラー: 完了日({deadline_str} / 利用可能時間:{format_seconds(available_sec)})までに"
                f"完了できないタスクがあります -> {details}"
            )

    total_sec = sum(t["duration_sec"] for t in tasks)
    max_possible_pcs = len(tasks)

    # ケースA: PC台数のみ指定（完了日なし）
    # 最短の終了時間（makespan最小）を達成できる範囲で、PC台数を最小化する
    if num_pcs_arg is not None and deadline_dt is None:
        if num_pcs_arg < 1:
            raise ValueError("エラー: PC台数は1以上を指定してください。")
        upper_pcs = min(num_pcs_arg, max_possible_pcs)
        # upper_pcs での最短終了時間（makespan）を求める
        _, _, best_makespan = simulate_assignment(tasks, upper_pcs, devices)
        # best_makespan 以下を達成できる最小のPC台数を探索
        chosen_pcs = upper_pcs
        for k in range(1, upper_pcs + 1):
            _, _, mk = simulate_assignment(tasks, k, devices)
            if mk <= best_makespan:
                chosen_pcs = k
                break
        return chosen_pcs, None, None, start_dt

    # ケースB: 完了日指定あり（PC台数指定あり／なし）
    if deadline_dt is not None and available_sec is not None:
        if num_pcs_arg is not None:
            if num_pcs_arg < 1:
                raise ValueError("エラー: PC台数は1以上を指定してください。")
            _, _, makespan_sec = simulate_assignment(tasks, num_pcs_arg, devices)
            if makespan_sec > available_sec:
                raise ValueError(
                    f"エラー: 指定されたPC台数({num_pcs_arg}台)では完了日({deadline_str})に間に合いません"
                    f"（予測終了所要時間:{format_seconds(makespan_sec)} > 利用可能時間:{format_seconds(available_sec)}）。"
                    f"PC台数を増やすか完了日を見直してください。"
                )
            return num_pcs_arg, available_sec, deadline_dt, start_dt
        else:
            # 完了日のみ指定：完了日までに終わる最小のPC台数を探索
            for k in range(1, max_possible_pcs + 1):
                _, _, makespan_sec = simulate_assignment(tasks, k, devices)
                if makespan_sec <= available_sec:
                    return k, available_sec, deadline_dt, start_dt
            raise ValueError(
                f"エラー: 最大台数({max_possible_pcs}台)を使用しても完了日({deadline_str})に間に合いません"
                f"（利用可能時間:{format_seconds(available_sec)}）。"
            )

    # ケースC: どちらも指定なし
    default_pcs = min(2, max_possible_pcs)
    _, _, best_makespan = simulate_assignment(tasks, default_pcs, devices)
    for k in range(1, default_pcs + 1):
        _, _, mk = simulate_assignment(tasks, k, devices)
        if mk <= best_makespan:
            return k, None, None, start_dt

    return default_pcs, None, None, start_dt


def export_output_excel(
    output_path: str,
    group_rows: List[Dict],
    pc_rows: List[Dict],
    devices: Dict[str, int],
    target_limit_sec: Optional[int],
    deadline_dt: Optional[datetime.datetime],
):
    """スケジュール結果を体裁良くExcelファイルに出力"""
    wb = openpyxl.Workbook()

    HEADER_FILL = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    HEADER_FONT = Font(name="Meiryo UI", size=11, bold=True, color="FFFFFF")
    ZEBRA_FILL = PatternFill(start_color="F2F4F8", end_color="F2F4F8", fill_type="solid")
    WHITE_FILL = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
    BODY_FONT = Font(name="Meiryo UI", size=10, color="1F2937")
    WARN_FILL = PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid")
    OK_FILL = PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid")
    THIN_SIDE = Side(border_style="thin", color="BFBFBF")
    BORDER = Border(left=THIN_SIDE, right=THIN_SIDE, top=THIN_SIDE, bottom=THIN_SIDE)

    # 1. PCサマリーシート
    ws_pc = wb.active
    ws_pc.title = "PCサマリー"
    headers_pc = ["PC", "タスクグループリスト", "合計所要時間", "合計時間(h)"]
    if target_limit_sec is not None:
        headers_pc.append("完了日判定")

    ws_pc.append(headers_pc)
    for col_idx in range(1, len(headers_pc) + 1):
        cell = ws_pc.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = BORDER
    ws_pc.row_dimensions[1].height = 28

    for r_idx, row in enumerate(pc_rows, start=2):
        hours_val = round(row["total_sec"] / 3600, 2)
        vals = [row["pc"], row["groups"], row["total_str"], hours_val]
        status = ""
        if target_limit_sec is not None:
            status = "期限内" if row["total_sec"] <= target_limit_sec else "超過"
            vals.append(status)

        ws_pc.append(vals)
        fill = ZEBRA_FILL if r_idx % 2 == 0 else WHITE_FILL
        for c_idx in range(1, len(vals) + 1):
            cell = ws_pc.cell(row=r_idx, column=c_idx)
            cell.fill = fill
            cell.font = BODY_FONT
            cell.border = BORDER
            cell.alignment = Alignment(horizontal="center", vertical="center")
            if c_idx == 5:
                cell.fill = OK_FILL if status == "期限内" else WARN_FILL
        ws_pc.row_dimensions[r_idx].height = 22

    chart = BarChart()
    chart.type = "col"
    chart.title = "PC別 合計所要時間 (時間)"
    chart.y_axis.title = "時間 (h)"
    data = Reference(ws_pc, min_col=4, min_row=1, max_row=len(pc_rows) + 1)
    cats = Reference(ws_pc, min_col=1, min_row=2, max_row=len(pc_rows) + 1)
    chart.add_data(data, titles_from_data=True)
    chart.set_categories(cats)
    chart.legend = None
    ws_pc.add_chart(chart, f"A{len(pc_rows) + 4}")

    pc_widths = [14, 30, 18, 16, 14]
    for i, w in enumerate(pc_widths[: len(headers_pc)], start=1):
        ws_pc.column_dimensions[get_column_letter(i)].width = w

    # 2. タスクグループ詳細シート
    ws_grp = wb.create_sheet(title="タスクグループ詳細")
    headers_grp = [
        "PC（タスクグループ）",
        "タスクリスト",
        "合計所要時間",
        "必要デバイス（重複除く）",
        "各タスク連続実行",
    ]
    ws_grp.append(headers_grp)
    for col_idx in range(1, len(headers_grp) + 1):
        cell = ws_grp.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = BORDER
    ws_grp.row_dimensions[1].height = 28

    for r_idx, row in enumerate(group_rows, start=2):
        vals = [
            row["group"],
            row["tasks"],
            row["duration_str"],
            row["devices"],
            row["flags"],
        ]
        ws_grp.append(vals)
        fill = ZEBRA_FILL if r_idx % 2 == 0 else WHITE_FILL
        for c_idx in range(1, len(vals) + 1):
            cell = ws_grp.cell(row=r_idx, column=c_idx)
            cell.fill = fill
            cell.font = BODY_FONT
            cell.border = BORDER
            cell.alignment = Alignment(
                horizontal="left" if c_idx in (2, 4) else "center",
                vertical="center",
            )
        ws_grp.row_dimensions[r_idx].height = 22

    grp_widths = [24, 32, 18, 34, 18]
    for i, w in enumerate(grp_widths, start=1):
        ws_grp.column_dimensions[get_column_letter(i)].width = w

    # 3. デバイス保有確認シート
    ws_dev = wb.create_sheet(title="デバイス保有確認")
    ws_dev.append(["デバイス名", "保有台数", "延べ利用グループ数"])
    for col_idx in range(1, 4):
        cell = ws_dev.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = BORDER

    for r_idx, (dev_name, count) in enumerate(devices.items(), start=2):
        used_groups = sum(
            1 for g in group_rows if dev_name in g["devices"].split(",")
        )
        ws_dev.append([dev_name, count, used_groups])
        fill = ZEBRA_FILL if r_idx % 2 == 0 else WHITE_FILL
        for c_idx in range(1, 4):
            cell = ws_dev.cell(row=r_idx, column=c_idx)
            cell.fill = fill
            cell.font = BODY_FONT
            cell.border = BORDER
            cell.alignment = Alignment(horizontal="center", vertical="center")

    ws_dev.column_dimensions["A"].width = 20
    ws_dev.column_dimensions["B"].width = 14
    ws_dev.column_dimensions["C"].width = 22

    wb.save(output_path)


def main():
    parser = argparse.ArgumentParser(
        description="複数PC・複数タスク 自動実行スケジューラー"
    )
    parser.add_argument(
        "-i", "--input", default="input_schedule.xlsx", help="入力Excelファイルパス"
    )
    parser.add_argument(
        "-o", "--output", default="output_schedule.xlsx", help="出力Excelファイルパス"
    )
    parser.add_argument(
        "-p", "--pcs", type=int, default=None, help="使用するPC台数（例: 2）"
    )
    parser.add_argument(
        "-d", "--deadline", type=str, default=None, help="完了日 YYYY-MM-DD（例: 2026-12-31）"
    )
    parser.add_argument(
        "-s", "--start", type=str, default=None, help="開始日 YYYY-MM-DD（省略時は当日）"
    )

    args = parser.parse_args()

    try:
        tasks, devices = load_input_excel(args.input)
        num_pcs, target_limit_sec, deadline_dt, start_dt = resolve_pcs_and_validate(
            tasks, devices, args.pcs, args.deadline, args.start
        )
        group_rows, pc_rows, makespan_sec = simulate_assignment(tasks, num_pcs, devices)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)

    est_end_dt = start_dt + datetime.timedelta(seconds=makespan_sec)
    print(f"タスク数: {len(tasks)}件 / 採用PC台数: {num_pcs}台 / 最短終了所要時間: {format_seconds(makespan_sec)} (目安完了日: {est_end_dt.strftime('%Y-%m-%d')})")
    if deadline_dt:
        print(f"目標完了日: {deadline_dt.strftime('%Y-%m-%d')} (上限: {format_seconds(target_limit_sec)})")

    export_output_excel(
        args.output, group_rows, pc_rows, devices, target_limit_sec, deadline_dt
    )
    print(f"スケジュールを出力しました: {args.output}")


if __name__ == "__main__":
    main()
