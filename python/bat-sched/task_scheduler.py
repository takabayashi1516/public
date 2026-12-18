#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
複数PC・複数タスク 自動実行スケジューラー
入力Excel（タスク一覧・デバイス一覧）を読み込み、
完了日・PC台数の指定に基づいてバッチ（タスクグループ）化およびPC割当を行い、
合計所要時間が均等になるようなスケジュールExcelを出力します。

特徴:
- 同じPCに接続するデバイスセットを極力変えない（同一デバイスセットのタスクを同一PCに集約）
- 完了日・PC台数の制約検証とエラー出力
- PC台数のみ指定時は最短終了時間を維持した最小PC台数を自動採用
- 入力Excelの注釈行（※ / ・ 等）を自動スキップ
"""

import argparse
import datetime
import re
import sys
import unicodedata
from typing import Dict, FrozenSet, List, Optional, Tuple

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
        if dev_name.startswith(("※", "・", "#")):
            continue
        count = int(row[1]) if row[1] is not None else 0
        devices[dev_name] = count

    ws_tasks = wb[task_sheet_name]
    tasks: List[Dict] = []
    for row in ws_tasks.iter_rows(min_row=2, values_only=True):
        if not row or not row[0]:
            continue
        task_name = normalize_str(row[0])
        if task_name.startswith(("※", "・", "#")):
            continue
        raw_devs = normalize_str(row[1]) if len(row) > 1 and row[1] else ""
        dev_list = [normalize_str(d) for d in re.split(r"[,、]", raw_devs) if d.strip()]
        continuous_str = normalize_str(row[2]) if len(row) > 2 and row[2] else "可"
        is_continuous = continuous_str == "可"
        duration_sec = parse_duration_to_seconds(row[3] if len(row) > 3 else 0)

        tasks.append({
            "name": task_name,
            "devices": dev_list,
            "unique_devices": frozenset(dev_list),
            "continuous": is_continuous,
            "duration_sec": duration_sec,
        })

    return tasks, devices


def build_batches_for_pc(pc_tasks: List[Dict], pc_id: str) -> List[Dict]:
    """
    同一PC内のタスクをバッチ（タスクグループ）化する。
    - 連続実行「可」は極力1つのバッチにまとめる
    - 連続実行「不可」はバッチ最後尾につなげる
    """
    cont_tasks = [t for t in pc_tasks if t["continuous"]]
    non_cont_tasks = [t for t in pc_tasks if not t["continuous"]]

    batches: List[List[Dict]] = []
    if cont_tasks:
        batches.append(list(cont_tasks))

    for nt in non_cont_tasks:
        placed = False
        for b in batches:
            if b and b[-1]["continuous"]:
                b.append(nt)
                placed = True
                break
        if not placed:
            batches.append([nt])

    pc_dev_set = sorted(list({d for t in pc_tasks for d in t["unique_devices"]}))
    pc_dev_str = ",".join(pc_dev_set)

    group_rows = []
    for idx, batch in enumerate(batches, start=1):
        g_name = f"{pc_id}_{idx}"
        t_names = ",".join(t["name"] for t in batch)
        b_sec = sum(t["duration_sec"] for t in batch)
        flags = ",".join("可" if t["continuous"] else "不可" for t in batch)
        group_rows.append({
            "group": g_name,
            "pc": pc_id,
            "tasks": t_names,
            "duration_sec": b_sec,
            "duration_str": format_seconds(b_sec),
            "devices": pc_dev_str,  # PCに接続するデバイスセットを固定表示
            "flags": flags,
        })
    return group_rows


def simulate_assignment(
    tasks: List[Dict], num_pcs: int, devices: Dict[str, int]
) -> Tuple[List[Dict], List[Dict], int, List[str]]:
    """
    同じPCに接続するデバイスセットを変えないようにタスクをPCへ割り当てる。
    1. 同一デバイスセット（frozenset）ごとにタスクをまとめる。
    2. 各デバイスセットの塊を、現在の合計所要時間が最小のPCへ割り当てる（LPT法）。
       ※ すでに同じデバイスセットが割り当てられているPCがあれば優先して合流させる。
    3. PC台数がデバイスセット数より少ない場合のみ、最小追加デバイス数のPCへ統合する。
    """
    warnings: List[str] = []

    # デバイスセットごとにタスクをグループ化
    clusters_map: Dict[FrozenSet[str], List[Dict]] = {}
    for t in tasks:
        clusters_map.setdefault(t["unique_devices"], []).append(t)

    # 合計所要時間の降順でクラスタをソート
    clusters = sorted(
        clusters_map.items(),
        key=lambda item: sum(t["duration_sec"] for t in item[1]),
        reverse=True,
    )

    pc_buckets = [
        {
            "pc_id": f"PC{i+1}",
            "tasks": [],
            "total_sec": 0,
            "device_set": set(),  # type: ignore
        }
        for i in range(num_pcs)
    ]

    for dev_set, cluster_tasks in clusters:
        cluster_sec = sum(t["duration_sec"] for t in cluster_tasks)

        # 1. すでに同じデバイスセットを持つPCがあれば、その中で最小負荷のPCを選択
        exact_pcs = [p for p in pc_buckets if p["device_set"] == dev_set]
        if exact_pcs:
            chosen = min(exact_pcs, key=lambda p: p["total_sec"])
        else:
            # 2. まだデバイスセットが未設定の空きPCがあれば割り当て（デバイスセットを固定）
            empty_pcs = [p for p in pc_buckets if not p["device_set"]]
            if empty_pcs:
                chosen = empty_pcs[0]
                chosen["device_set"] = set(dev_set)
            else:
                # 3. PC台数が不足している場合：追加デバイス数が最小、かつ合計時間が最小のPCへ統合
                chosen = min(
                    pc_buckets,
                    key=lambda p: (len(dev_set - p["device_set"]), p["total_sec"]),
                )
                added = sorted(list(dev_set - chosen["device_set"]))
                if added:
                    warnings.append(
                        f"{chosen['pc_id']} の接続デバイスセットに {', '.join(added)} を追加しました（PC台数上限のため）。"
                    )
                chosen["device_set"].update(dev_set)

        chosen["tasks"].extend(cluster_tasks)
        chosen["total_sec"] += cluster_sec

    group_rows: List[Dict] = []
    pc_rows: List[Dict] = []
    makespan_sec = 0

    for pc in pc_buckets:
        pc_id = pc["pc_id"]
        pc_tasks = pc["tasks"]
        if pc["total_sec"] > makespan_sec:
            makespan_sec = pc["total_sec"]

        pc_groups = build_batches_for_pc(pc_tasks, pc_id)
        group_rows.extend(pc_groups)

        group_names = [g["group"] for g in pc_groups]
        dev_str = ",".join(sorted(list(pc["device_set"])))
        pc_rows.append({
            "pc": pc_id,
            "groups": ",".join(group_names) if group_names else "-",
            "devices": dev_str,
            "total_sec": pc["total_sec"],
            "total_str": format_seconds(pc["total_sec"]),
        })

    return group_rows, pc_rows, makespan_sec, warnings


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

        over_tasks = [t for t in tasks if t["duration_sec"] > available_sec]
        if over_tasks:
            details = "、".join(
                f"{t['name']}(所要:{format_seconds(t['duration_sec'])})"
                for t in over_tasks
            )
            raise ValueError(
                f"エラー: 完了日({deadline_str} / 利用可能時間:{format_seconds(available_sec)})までに"
                f"完了できないタスクがあります -> {details}"
            )

    distinct_clusters = len({t["unique_devices"] for t in tasks})
    max_possible_pcs = max(1, min(len(tasks), distinct_clusters))

    # ケースA: PC台数のみ指定（完了日なし）
    if num_pcs_arg is not None and deadline_dt is None:
        if num_pcs_arg < 1:
            raise ValueError("エラー: PC台数は1以上を指定してください。")
        upper_pcs = num_pcs_arg
        _, _, best_makespan, _ = simulate_assignment(tasks, upper_pcs, devices)
        chosen_pcs = upper_pcs
        for k in range(1, upper_pcs + 1):
            _, _, mk, _ = simulate_assignment(tasks, k, devices)
            if mk <= best_makespan:
                chosen_pcs = k
                break
        return chosen_pcs, None, None, start_dt

    # ケースB: 完了日指定あり
    if deadline_dt is not None and available_sec is not None:
        if num_pcs_arg is not None:
            if num_pcs_arg < 1:
                raise ValueError("エラー: PC台数は1以上を指定してください。")
            _, _, makespan_sec, _ = simulate_assignment(tasks, num_pcs_arg, devices)
            if makespan_sec > available_sec:
                raise ValueError(
                    f"エラー: 指定されたPC台数({num_pcs_arg}台)では完了日({deadline_str})に間に合いません"
                    f"（予測終了所要時間:{format_seconds(makespan_sec)} > 利用可能時間:{format_seconds(available_sec)}）。"
                    f"PC台数を増やすか完了日を見直してください。"
                )
            return num_pcs_arg, available_sec, deadline_dt, start_dt
        else:
            for k in range(1, max_possible_pcs + 1):
                _, _, makespan_sec, _ = simulate_assignment(tasks, k, devices)
                if makespan_sec <= available_sec:
                    return k, available_sec, deadline_dt, start_dt
            raise ValueError(
                f"エラー: 最大台数({max_possible_pcs}台)を使用しても完了日({deadline_str})に間に合いません"
                f"（利用可能時間:{format_seconds(available_sec)}）。"
            )

    # ケースC: どちらも指定なし（デバイスセット数に合わせて最小PC台数を算出）
    default_pcs = max_possible_pcs
    _, _, best_makespan, _ = simulate_assignment(tasks, default_pcs, devices)
    for k in range(1, default_pcs + 1):
        _, _, mk, _ = simulate_assignment(tasks, k, devices)
        if mk <= best_makespan:
            return k, None, None, start_dt

    return default_pcs, None, None, start_dt


def export_output_excel(
    output_path: str,
    group_rows: List[Dict],
    pc_rows: List[Dict],
    devices: Dict[str, int],
    target_limit_sec: Optional[int],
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
    headers_pc = ["PC", "接続デバイスセット", "タスクグループリスト", "合計所要時間", "合計時間(h)"]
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
        vals = [row["pc"], row["devices"], row["groups"], row["total_str"], hours_val]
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
            cell.alignment = Alignment(
                horizontal="left" if c_idx in (2, 3) else "center",
                vertical="center",
            )
            if c_idx == 6:
                cell.fill = OK_FILL if status == "期限内" else WARN_FILL
        ws_pc.row_dimensions[r_idx].height = 22

    chart = BarChart()
    chart.type = "col"
    chart.title = "PC別 合計所要時間 (時間)"
    chart.y_axis.title = "時間 (h)"
    data = Reference(ws_pc, min_col=5, min_row=1, max_row=len(pc_rows) + 1)
    cats = Reference(ws_pc, min_col=1, min_row=2, max_row=len(pc_rows) + 1)
    chart.add_data(data, titles_from_data=True)
    chart.set_categories(cats)
    chart.legend = None
    ws_pc.add_chart(chart, f"A{len(pc_rows) + 4}")

    pc_widths = [14, 34, 30, 18, 16, 14]
    for i, w in enumerate(pc_widths[: len(headers_pc)], start=1):
        ws_pc.column_dimensions[get_column_letter(i)].width = w

    # 2. タスクグループ詳細シート
    ws_grp = wb.create_sheet(title="タスクグループ詳細")
    headers_grp = [
        "PC（タスクグループ）",
        "タスクリスト",
        "合計所要時間",
        "PC接続デバイスセット",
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

    grp_widths = [24, 36, 18, 36, 18]
    for i, w in enumerate(grp_widths, start=1):
        ws_grp.column_dimensions[get_column_letter(i)].width = w

    # 3. デバイス保有確認シート
    ws_dev = wb.create_sheet(title="デバイス保有確認")
    ws_dev.append(["デバイス名", "保有台数", "割当PC数"])
    for col_idx in range(1, 4):
        cell = ws_dev.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = BORDER

    for r_idx, (dev_name, count) in enumerate(devices.items(), start=2):
        used_pcs = sum(
            1 for p in pc_rows if dev_name in p["devices"].split(",")
        )
        ws_dev.append([dev_name, count, used_pcs])
        fill = ZEBRA_FILL if r_idx % 2 == 0 else WHITE_FILL
        for c_idx in range(1, 4):
            cell = ws_dev.cell(row=r_idx, column=c_idx)
            cell.fill = fill
            cell.font = BODY_FONT
            cell.border = BORDER
            cell.alignment = Alignment(horizontal="center", vertical="center")

    ws_dev.column_dimensions["A"].width = 20
    ws_dev.column_dimensions["B"].width = 14
    ws_dev.column_dimensions["C"].width = 16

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
        "-p", "--pcs", type=int, default=None, help="使用するPC台数（例: 4）"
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
        group_rows, pc_rows, makespan_sec, warnings = simulate_assignment(
            tasks, num_pcs, devices
        )
    except ValueError as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)

    for w in warnings:
        print(f"[警告] {w}", file=sys.stderr)

    est_end_dt = start_dt + datetime.timedelta(seconds=makespan_sec)
    print(
        f"タスク数: {len(tasks)}件 / 採用PC台数: {num_pcs}台 / "
        f"最短終了所要時間: {format_seconds(makespan_sec)} (目安完了日: {est_end_dt.strftime('%Y-%m-%d')})"
    )
    if deadline_dt:
        print(
            f"目標完了日: {deadline_dt.strftime('%Y-%m-%d')} "
            f"(上限: {format_seconds(target_limit_sec)})"
        )

    export_output_excel(args.output, group_rows, pc_rows, devices, target_limit_sec)
    print(f"スケジュールを出力しました: {args.output}")


if __name__ == "__main__":
    main()
