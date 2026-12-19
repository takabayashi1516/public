#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
複数PC・複数タスク 自動実行スケジューラー（モバイルFeliCa構成・資源制約最適化版）
入力Excel（タスク一覧・デバイス一覧、任意でPC構成シート）を読み込み、
デバイス保有台数上限を厳守しつつ、PCごとの接続デバイス構成と
上位互換流用（空き枠活用）・局所改善（付け替え/入替）で最短終了時間を狙います。
"""

import argparse
import datetime
import re
import sys
import unicodedata
from typing import Dict, List, Optional, Set, Tuple

import openpyxl
from openpyxl.chart import BarChart, Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


def normalize_str(s: str) -> str:
  """全角英数・空白を半角に正規化し、前後空白を除去"""
  if s is None:
    return ""
  return unicodedata.normalize("NFKC", str(s)).strip()


def split_csv_items(raw: str) -> List[str]:
  if not raw:
    return []
  return [
      normalize_str(x)
      for x in re.split(r"[,、/／]", normalize_str(raw))
      if x.strip()
  ]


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


def load_input_excel(
    file_path: str,
) -> Tuple[List[Dict], Dict[str, int], Dict[str, Set[str]]]:
  """入力Excelからタスク一覧・デバイス一覧・（任意）PC構成を読み込む"""
  wb = openpyxl.load_workbook(file_path, data_only=True)

  task_sheet_name = None
  dev_sheet_name = None
  pc_sheet_name = None

  for name in wb.sheetnames:
    norm_name = normalize_str(name)
    if "PC構成" in norm_name or "PC設定" in norm_name:
      pc_sheet_name = name
    elif "タスク" in norm_name:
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

  pc_configs: Dict[str, Set[str]] = {}
  if pc_sheet_name:
    ws_pc = wb[pc_sheet_name]
    for row in ws_pc.iter_rows(min_row=2, values_only=True):
      if not row or not row[0]:
        continue
      pc_name = normalize_str(row[0])
      if pc_name.startswith(("※", "・", "#")):
        continue
      raw_devs = normalize_str(row[1]) if len(row) > 1 and row[1] else ""
      pc_configs[pc_name] = set(split_csv_items(raw_devs))

  ws_tasks = wb[task_sheet_name]
  tasks: List[Dict] = []
  for row in ws_tasks.iter_rows(min_row=2, values_only=True):
    if not row or not row[0]:
      continue
    task_name = normalize_str(row[0])
    if task_name.startswith(("※", "・", "#")):
      continue
    raw_devs = normalize_str(row[1]) if len(row) > 1 and row[1] else ""
    dev_list = split_csv_items(raw_devs)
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

  return tasks, devices, pc_configs


def build_batches_for_pc(
    pc_tasks: List[Dict], pc_id: str, pc_dev_set: Set[str]
) -> List[Dict]:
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

  pc_dev_str = ",".join(sorted(pc_dev_set))
  group_rows = []
  for idx, batch in enumerate(batches, start=1):
    g_name = f"{pc_id}_{idx}"
    t_names = ",".join(t["name"] for t in batch)
    b_sec = sum(t["duration_sec"] for t in batch)
    flags = ",".join("可" if t["continuous"] else "不可" for t in batch)
    used_devs = sorted({d for t in batch for d in t["unique_devices"]})
    group_rows.append({
        "group": g_name,
        "pc": pc_id,
        "tasks": t_names,
        "duration_sec": b_sec,
        "duration_str": format_seconds(b_sec),
        "pc_devices": pc_dev_str,
        "batch_devices": ",".join(used_devs),
        "flags": flags,
    })
  return group_rows


def initialize_pc_buckets(
    num_pcs: int, pc_configs: Dict[str, Set[str]]
) -> Tuple[List[Dict], List[str]]:
  """PCバケットを初期化する"""
  warnings: List[str] = []
  buckets: List[Dict] = []

  configured_names = list(pc_configs.keys())
  for i in range(num_pcs):
    pc_id = configured_names[i] if i < len(configured_names) else f"TG{i+1}"
    fixed = pc_id in pc_configs
    dev_set = set(pc_configs[pc_id]) if fixed else set()
    buckets.append({
        "pc_id": pc_id,
        "device_set": dev_set,
        "fixed": fixed,
        "tasks": [],
        "total_sec": 0,
    })

  if pc_configs and len(pc_configs) < num_pcs:
    warnings.append(
        f"PC構成シートの定義数({len(pc_configs)})よりPC台数({num_pcs})が多いため、"
        f"余剰PCは自動構成になります。"
    )
  elif pc_configs and len(pc_configs) > num_pcs:
    warnings.append(
        f"PC構成シートの定義数({len(pc_configs)})よりPC台数({num_pcs})が少ないため、"
        f"先頭{num_pcs}台のみ使用します。"
    )

  return buckets, warnings


def count_device_violations(
    pc_buckets: List[Dict], devices: Dict[str, int]
) -> Tuple[int, List[str]]:
  """各PCの接続デバイスセットから、保有台数超過数と違反メッセージ一覧を返す"""
  violation_total = 0
  messages: List[str] = []
  for dev_name, capacity in devices.items():
    used_pcs = sum(1 for p in pc_buckets if dev_name in p["device_set"])
    if used_pcs > capacity:
      diff = used_pcs - capacity
      violation_total += diff
      messages.append(
          f"デバイス「{dev_name}」の割当PC数({used_pcs})が保有台数({capacity})を超えています。"
      )
  return violation_total, messages


def would_exceed_capacity(
    pc_buckets: List[Dict],
    target_idx: int,
    extra_devs: Set[str],
    devices: Dict[str, int],
) -> bool:
  """target_idx のPCに extra_devs を追加した場合に保有台数上限を超えるか判定"""
  for dev in extra_devs:
    cap = devices.get(dev)
    if cap is None:
      raise ValueError(f"未登録のデバイスです: {dev}")
      # continue
    if dev not in pc_buckets[target_idx]["device_set"]:
      used = sum(1 for p in pc_buckets if dev in p["device_set"])
      if used + 1 > cap:
        return True
  return False


def optimize_local_moves(
    pc_buckets: List[Dict], devices: Dict[str, int]
) -> None:
  """
    資源制約（保有台数超過の増加禁止）を守りつつ、
    互換PC間でタスクを付け替えて最大合計所要時間（makespan）を短縮する。
    """
  max_iter = 200
  for _ in range(max_iter):
    improved = False
    cur_violations, _ = count_device_violations(pc_buckets, devices)
    cur_makespan = max((p["total_sec"] for p in pc_buckets), default=0)

    # 最も負荷が高いPCからタスクを別の互換PCへ移動
    pc_order = sorted(
        range(len(pc_buckets)),
        key=lambda i: pc_buckets[i]["total_sec"],
        reverse=True,
    )
    for src_i in pc_order:
      src = pc_buckets[src_i]
      if len(src["tasks"]) <= 1:
        continue
      for task in list(src["tasks"]):
        req = task["unique_devices"]
        for dst_i, dst in enumerate(pc_buckets):
          if dst_i == src_i:
            continue
          if not req.issubset(dst["device_set"]):
            continue
          new_src_total = src["total_sec"] - task["duration_sec"]
          new_dst_total = dst["total_sec"] + task["duration_sec"]
          other_max = max(
              (
                  p["total_sec"]
                  for k, p in enumerate(pc_buckets)
                  if k not in (src_i, dst_i)
              ),
              default=0,
          )
          new_makespan = max(new_src_total, new_dst_total, other_max)
          if new_makespan < cur_makespan:
            src["tasks"].remove(task)
            src["total_sec"] = new_src_total
            dst["tasks"].append(task)
            dst["total_sec"] = new_dst_total
            improved = True
            break
        if improved:
          break
      if improved:
        break

    if not improved:
      break


def simulate_assignment(
    tasks: List[Dict],
    num_pcs: int,
    devices: Dict[str, int],
    pc_configs: Optional[Dict[str, Set[str]]] = None,
    strict_config: bool = False,
    enforce_device_cap: bool = False,
) -> Tuple[List[Dict], List[Dict], int, List[str]]:
  """
    資源（デバイス保有台数・PC構成）＞ 所要時間の優先度でタスクを割り当てる。
    """
  pc_configs = pc_configs or {}
  pc_buckets, warnings = initialize_pc_buckets(num_pcs, pc_configs)

  # デバイスセットをフルで使うタスクを優先（必要デバイス数→所要時間の降順）
  sorted_tasks = sorted(
      tasks,
      key=lambda t: (len(t["unique_devices"]), t["duration_sec"]),
      reverse=True,
  )

  for task in sorted_tasks:
    req = task["unique_devices"]

    exact_pcs = [p for p in pc_buckets if p["device_set"] == req]
    compatible_pcs = [p for p in pc_buckets if req.issubset(p["device_set"])]

    if exact_pcs:
      chosen = min(exact_pcs, key=lambda p: p["total_sec"])
    elif compatible_pcs:
      chosen = min(
          compatible_pcs,
          key=lambda p: (
              len(p["device_set"] - req),
              p["total_sec"],
              0 if p["fixed"] else 1,
          ),
      )
    else:
      # 未設定PCがあれば、保有台数を超えない範囲で優先割り当て
      empty_indices = [
          i
          for i, p in enumerate(pc_buckets)
          if not p["device_set"] and not p["fixed"]
      ]
      feasible_empty = [
          i
          for i in empty_indices
          if not would_exceed_capacity(pc_buckets, i, set(req), devices)
      ]
      if feasible_empty:
        chosen = pc_buckets[feasible_empty[0]]
        chosen["device_set"] = set(req)
      elif strict_config:
        raise ValueError(
            f"エラー: タスク「{task['name']}」の必要デバイス({','.join(sorted(req))})を"
            f"満たすPC構成が存在しません。"
        )
      else:
        # 既存PC（非固定優先）の拡張候補から、保有台数超過を起こさないPCを最優先
        candidate_indices = [
            i for i, p in enumerate(pc_buckets) if not p["fixed"]
        ]
        if not candidate_indices:
          candidate_indices = list(range(len(pc_buckets)))

        best_i = min(
            candidate_indices,
            key=lambda i: (
                1
                if would_exceed_capacity(pc_buckets, i, set(req), devices)
                else 0,
                len(req - pc_buckets[i]["device_set"]),
                pc_buckets[i]["total_sec"],
            ),
        )
        chosen = pc_buckets[best_i]
        added = sorted(list(req - chosen["device_set"]))
        if added:
          warnings.append(
              f"{chosen['pc_id']} の接続デバイスセットに {', '.join(added)}"
              f" を追加しました（タスク「{task['name']}」対応のため）。"
          )
        chosen["device_set"].update(req)

    chosen["tasks"].append(task)
    chosen["total_sec"] += task["duration_sec"]

  # 互換PC間での局所改善
  optimize_local_moves(pc_buckets, devices)

  violation_total, violation_msgs = count_device_violations(pc_buckets, devices)
  if enforce_device_cap and violation_total > 0:
    raise ValueError(" / ".join(violation_msgs))

  warnings.extend(violation_msgs)

  group_rows: List[Dict] = []
  pc_rows: List[Dict] = []
  makespan_sec = 0

  for pc in pc_buckets:
    pc_id = pc["pc_id"]
    pc_tasks = pc["tasks"]
    if pc["total_sec"] > makespan_sec:
      makespan_sec = pc["total_sec"]

    pc_groups = build_batches_for_pc(pc_tasks, pc_id, pc["device_set"])
    group_rows.extend(pc_groups)

    group_names = [g["group"] for g in pc_groups]
    dev_str = ",".join(sorted(pc["device_set"]))
    pc_rows.append({
        "pc": pc_id,
        "devices": dev_str,
        "groups": ",".join(group_names) if group_names else "-",
        "task_count": len(pc_tasks),
        "total_sec": pc["total_sec"],
        "total_str": format_seconds(pc["total_sec"]),
    })

  return group_rows, pc_rows, makespan_sec, warnings


def resolve_pcs_and_validate(
    tasks: List[Dict],
    devices: Dict[str, int],
    pc_configs: Dict[str, Set[str]],
    num_pcs_arg: Optional[int],
    deadline_str: Optional[str],
    start_date_str: Optional[str],
    strict_config: bool,
) -> Tuple[
    int, Optional[int], Optional[datetime.datetime], datetime.datetime, bool
]:
  """
    完了日・PC台数の制約検証と、資源上限を満たす最小PC台数の算出。
    戻り値: (num_pcs, target_limit_sec, deadline_dt, start_dt, enforce_device_cap)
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
          f"エラー: 完了日({deadline_str} /"
          f" 利用可能時間:{format_seconds(available_sec)})までに完了できないタスクがあります"
          f" -> {details}"
      )

  max_possible_pcs = max(len(tasks), len(pc_configs), 1)
  start_k = len(pc_configs) if pc_configs else 1

  # ケースB: 完了日指定あり
  if deadline_dt is not None and available_sec is not None:
    if num_pcs_arg is not None:
      if num_pcs_arg < 1:
        raise ValueError("エラー: PC台数は1以上を指定してください。")
      # 1. まず指定台数で上限内に収まるか確認
      cap_errors = []
      try:
        _, _, makespan_sec, _ = simulate_assignment(
            tasks,
            num_pcs_arg,
            devices,
            pc_configs,
            strict_config,
            enforce_device_cap=True,
        )
        if makespan_sec <= available_sec:
          return num_pcs_arg, available_sec, deadline_dt, start_dt, True
        deadline_err = (
            f"エラー: 指定されたPC台数({num_pcs_arg}台)では完了日({deadline_str})に間に合いません"
            f"（予測終了所要時間:{format_seconds(makespan_sec)} >"
            f" 利用可能時間:{format_seconds(available_sec)}）。"
        )
      except ValueError as e:
        cap_errors.append(str(e))
        deadline_err = None

      # 2. 期限に余裕がある場合、指定台数以下（1..num_pcs_arg-1）で上限内に収まる最小台数を探索
      feasible_lower = []
      for k in range(max(1, start_k), num_pcs_arg):
        try:
          _, _, mk, _ = simulate_assignment(
              tasks,
              k,
              devices,
              pc_configs,
              strict_config,
              enforce_device_cap=True,
          )
          if mk <= available_sec:
            feasible_lower.append((mk, k))
        except ValueError:
          continue
      if feasible_lower:
        best_mk = min(mk for mk, _ in feasible_lower)
        best_k = min(k for mk, k in feasible_lower if mk == best_mk)
        print(
            f"[情報] 指定PC台数({num_pcs_arg}台)ではデバイス保有台数上限を超過するため、"
            f"上限内に収まる {best_k}台"
            f" に自動調整して期限({deadline_str})内で計画します。",
            file=sys.stderr,
        )
        return best_k, available_sec, deadline_dt, start_dt, True

      if deadline_err:
        raise ValueError(deadline_err)
      detail = cap_errors[0] if cap_errors else "保有台数上限を超過"
      raise ValueError(
          f"エラー: 指定されたPC台数({num_pcs_arg}台)以下ではデバイス保有台数上限を満たす割り当てができません"
          f" （期限 {deadline_str} の可否以前の上限違反: {detail}）。"
      )
    else:
      # 完了日のみ指定：資源上限を守りつつ期限内に収まる最小PC台数を探索
      for k in range(max(1, start_k), max_possible_pcs + 1):
        try:
          _, _, makespan_sec, _ = simulate_assignment(
              tasks,
              k,
              devices,
              pc_configs,
              strict_config,
              enforce_device_cap=True,
          )
          if makespan_sec <= available_sec:
            return k, available_sec, deadline_dt, start_dt, True
        except ValueError:
          continue
      raise ValueError(
          f"エラー: デバイス保有台数上限を守ったまま最大台数({max_possible_pcs}台)を使用しても"
          f"完了日({deadline_str})に間に合いません（利用可能時間:{format_seconds(available_sec)}）。"
      )

  # ケースA: PC台数のみ指定 -> 資源上限を満たす範囲で最短終了時間＆最小PC台数
  if num_pcs_arg is not None:
    if num_pcs_arg < 1:
      raise ValueError("エラー: PC台数は1以上を指定してください。")
    feasible_results = []
    for k in range(max(1, start_k), num_pcs_arg + 1):
      try:
        _, _, mk, _ = simulate_assignment(
            tasks, k, devices, pc_configs, strict_config, enforce_device_cap=True
        )
        feasible_results.append((mk, k))
      except ValueError:
        continue
    if feasible_results:
      best_mk = min(mk for mk, _ in feasible_results)
      best_k = min(k for mk, k in feasible_results if mk == best_mk)
      return best_k, None, None, start_dt, True
    raise ValueError(
        f"エラー: 指定されたPC台数({num_pcs_arg}台)以下では、デバイス保有台数上限を満たす割り当てができません。"
    )

  # ケースC: どちらも指定なし
  default_pcs = len(pc_configs) if pc_configs else min(2, len(tasks))
  return max(1, default_pcs), None, None, start_dt, True


def compute_required_devices_for_pcs(
    tasks: List[Dict],
    num_pcs: int,
    devices: Dict[str, int],
) -> Tuple[List[Dict], List[Dict], int]:
  """
    指定したPC台数で負荷均等（LPT＋デバイス親和性）に振り分けた場合の
    PC別割当と、必要デバイス台数・過不足を算出する。
    """
  sorted_tasks = sorted(
      tasks,
      key=lambda t: (t["duration_sec"], len(t["unique_devices"])),
      reverse=True,
  )
  pcs = [
      {"pc": f"PC{i+1}", "tasks": [], "total_sec": 0, "devices": set()}
      for i in range(max(1, num_pcs))
  ]
  for t in sorted_tasks:
    req = set(t["unique_devices"])
    chosen = min(pcs, key=lambda p: (p["total_sec"], -len(p["devices"] & req)))
    chosen["tasks"].append(t)
    chosen["total_sec"] += t["duration_sec"]
    chosen["devices"].update(req)

  # 局所改善（makespan短縮）
  for _ in range(200):
    improved = False
    cur_mk = max((p["total_sec"] for p in pcs), default=0)
    order = sorted(
        range(len(pcs)), key=lambda i: pcs[i]["total_sec"], reverse=True
    )
    for si in order:
      src = pcs[si]
      if len(src["tasks"]) <= 1:
        continue
      for t in list(src["tasks"]):
        for di, dst in enumerate(pcs):
          if di == si:
            continue
          ns = src["total_sec"] - t["duration_sec"]
          nd = dst["total_sec"] + t["duration_sec"]
          other = max(
              (
                  p["total_sec"]
                  for k, p in enumerate(pcs)
                  if k not in (si, di)
              ),
              default=0,
          )
          if max(ns, nd, other) < cur_mk:
            src["tasks"].remove(t)
            src["total_sec"] = ns
            dst["tasks"].append(t)
            dst["total_sec"] = nd
            improved = True
            break
        if improved:
          break
      if improved:
        break
    if not improved:
      break

  # 再集計（移動後のPC別使用デバイス）
  pc_summary = []
  for p in pcs:
    devs = sorted({d for t in p["tasks"] for d in t["unique_devices"]})
    p["devices"] = set(devs)
    pc_summary.append({
        "pc": p["pc"],
        "devices": ",".join(devs),
        "task_count": len(p["tasks"]),
        "total_sec": p["total_sec"],
        "total_str": format_seconds(p["total_sec"]),
    })

  all_dev_names = list(devices.keys())
  for p in pcs:
    for d in sorted(p["devices"]):
      if d not in devices:
        all_dev_names.append(d)

  dev_rows = []
  for d in all_dev_names:
    owned = devices.get(d, 0)
    req_cnt = sum(1 for p in pcs if d in p["devices"])
    shortage = max(0, req_cnt - owned)
    dev_rows.append({
        "device": d,
        "owned": owned,
        "required": req_cnt,
        "diff": req_cnt - owned,
        "shortage": shortage,
        "status": "不足" if shortage > 0 else "OK",
    })

  makespan_sec = max((p["total_sec"] for p in pcs), default=0)
  return pc_summary, dev_rows, makespan_sec


def export_output_excel(
    output_path: str,
    group_rows: List[Dict],
    pc_rows: List[Dict],
    devices: Dict[str, int],
    target_limit_sec: Optional[int],
    required_dev_rows: Optional[List[Dict]] = None,
    required_pc_rows: Optional[List[Dict]] = None,
    required_pcs_num: Optional[int] = None,
):
  """スケジュール結果を体裁良くExcelファイルに出力"""
  wb = openpyxl.Workbook()

  HEADER_FILL = PatternFill(
      start_color="1F4E78", end_color="1F4E78", fill_type="solid"
  )
  HEADER_FONT = Font(name="Meiryo UI", size=11, bold=True, color="FFFFFF")
  ZEBRA_FILL = PatternFill(
      start_color="F2F4F8", end_color="F2F4F8", fill_type="solid"
  )
  WHITE_FILL = PatternFill(
      start_color="FFFFFF", end_color="FFFFFF", fill_type="solid"
  )
  BODY_FONT = Font(name="Meiryo UI", size=10, color="1F2937")
  WARN_FILL = PatternFill(
      start_color="FCE4D6", end_color="FCE4D6", fill_type="solid"
  )
  OK_FILL = PatternFill(
      start_color="E2EFDA", end_color="E2EFDA", fill_type="solid"
  )
  THIN_SIDE = Side(border_style="thin", color="BFBFBF")
  BORDER = Border(
      left=THIN_SIDE, right=THIN_SIDE, top=THIN_SIDE, bottom=THIN_SIDE
  )

  ws_pc = wb.active
  ws_pc.title = "PCサマリー"
  headers_pc = [
      "PC",
      "接続Devices",
      "TGリスト",
      "割当タスク数",
      "合計所要時間",
      "合計時間(h)",
  ]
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
    vals = [
        row["pc"].replace("TG", "PC"),
        row["devices"],
        row["groups"],
        row["task_count"],
        row["total_str"],
        hours_val,
    ]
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
      if c_idx == 7:
        cell.fill = OK_FILL if status == "期限内" else WARN_FILL
    ws_pc.row_dimensions[r_idx].height = 22

  chart = BarChart()
  chart.type = "col"
  chart.title = "PC別 合計所要時間 (時間)"
  chart.y_axis.title = "時間 (h)"
  data = Reference(ws_pc, min_col=6, min_row=1, max_row=len(pc_rows) + 1)
  cats = Reference(ws_pc, min_col=1, min_row=2, max_row=len(pc_rows) + 1)
  chart.add_data(data, titles_from_data=True)
  chart.set_categories(cats)
  chart.legend = None
  ws_pc.add_chart(chart, f"A{len(pc_rows) + 4}")

  pc_widths = [14, 28, 30, 14, 18, 16, 14]
  for i, w in enumerate(pc_widths[: len(headers_pc)], start=1):
    ws_pc.column_dimensions[get_column_letter(i)].width = w

  ws_grp = wb.create_sheet(title="タスクグループ詳細")
  headers_grp = [
      "(T)ask(G)roup",
      "TaskList",
      "合計所要時間",
      "接続Devices",
      "TG利用Devices",
      "連続実行",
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
        row["pc_devices"],
        row["batch_devices"],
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
          horizontal="left" if c_idx in (2, 4, 5) else "center",
          vertical="center",
      )
    ws_grp.row_dimensions[r_idx].height = 22

  grp_widths = [24, 36, 18, 26, 26, 18]
  for i, w in enumerate(grp_widths, start=1):
    ws_grp.column_dimensions[get_column_letter(i)].width = w

  ws_dev = wb.create_sheet(title="デバイス保有確認")
  ws_dev.append(["デバイス名", "保有台数", "割当PC数"])
  for col_idx in range(1, 4):
    cell = ws_dev.cell(row=1, column=col_idx)
    cell.fill = HEADER_FILL
    cell.font = HEADER_FONT
    cell.alignment = Alignment(horizontal="center", vertical="center")
    cell.border = BORDER

  for r_idx, (dev_name, count) in enumerate(devices.items(), start=2):
    used_pcs = sum(1 for p in pc_rows if dev_name in p["devices"].split(","))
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

  if required_dev_rows is not None:
    ws_req = wb.create_sheet(title="必要デバイス試算")
    title_text = (
        f"PC{required_pcs_num}台 均等分散時の必要デバイス試算"
        if required_pcs_num
        else "必要デバイス試算"
    )
    ws_req.cell(row=1, column=1, value=title_text).font = Font(
        name="Meiryo UI", size=11, bold=True, color="1F4E78"
    )
    headers_req = [
        "デバイス名",
        "保有台数",
        "必要台数(算出)",
        "過不足",
        "不足台数",
        "判定",
    ]
    for col_idx, h in enumerate(headers_req, start=1):
      cell = ws_req.cell(row=2, column=col_idx, value=h)
      cell.fill = HEADER_FILL
      cell.font = HEADER_FONT
      cell.alignment = Alignment(horizontal="center", vertical="center")
      cell.border = BORDER
    ws_req.row_dimensions[2].height = 26

    for r_idx, row in enumerate(required_dev_rows, start=3):
      vals = [
          row["device"],
          row["owned"],
          row["required"],
          row["diff"],
          row["shortage"],
          row["status"],
      ]
      fill = ZEBRA_FILL if r_idx % 2 == 0 else WHITE_FILL
      for c_idx, v in enumerate(vals, start=1):
        cell = ws_req.cell(row=r_idx, column=c_idx, value=v)
        cell.fill = (
            WARN_FILL
            if (c_idx == 6 and row["status"] == "不足")
            else (OK_FILL if c_idx == 6 else fill)
        )
        cell.font = BODY_FONT
        cell.border = BORDER
        cell.alignment = Alignment(
            horizontal="left" if c_idx == 1 else "center", vertical="center"
        )
      ws_req.row_dimensions[r_idx].height = 22

    for col_idx, w in enumerate([20, 14, 18, 12, 14, 12], start=1):
      ws_req.column_dimensions[get_column_letter(col_idx)].width = w

    if required_pc_rows:
      start_r = len(required_dev_rows) + 5
      ws_req.cell(row=start_r, column=1, value="PC別 試算内訳").font = Font(
          name="Meiryo UI", size=11, bold=True, color="1F4E78"
      )
      pc_hdrs = ["PC", "必要接続デバイス", "割当タスク数", "合計所要時間"]
      for col_idx, h in enumerate(pc_hdrs, start=1):
        c = ws_req.cell(row=start_r + 1, column=col_idx, value=h)
        c.fill = HEADER_FILL
        c.font = HEADER_FONT
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = BORDER
      for i, p in enumerate(required_pc_rows, start=start_r + 2):
        vals = [p["pc"], p["devices"], p["task_count"], p["total_str"]]
        for col_idx, v in enumerate(vals, start=1):
          c = ws_req.cell(row=i, column=col_idx, value=v)
          c.font = BODY_FONT
          c.border = BORDER
          c.alignment = Alignment(
              horizontal="left" if col_idx == 2 else "center", vertical="center"
          )

  wb.save(output_path)


def main():
  parser = argparse.ArgumentParser(
      description="複数PC・複数タスク 自動実行スケジューラー（FeliCa構成・資源制約最適化対応）"
  )
  parser.add_argument(
      "-i", "--input", default="input_schedule.xlsx", help="入力Excelファイルパス"
  )
  parser.add_argument(
      "-o",
      "--output",
      default="output_schedule.xlsx",
      help="出力Excelファイルパス",
  )
  parser.add_argument("-p", "--pcs", type=int, default=None, help="使用するPC台数")
  parser.add_argument(
      "-d", "--deadline", type=str, default=None, help="完了日 YYYY-MM-DD"
  )
  parser.add_argument(
      "-s", "--start", type=str, default=None, help="開始日 YYYY-MM-DD"
  )
  parser.add_argument(
      "--strict-config",
      action="store_true",
      help="PC構成シートのデバイスセットを厳守し、収まらないタスクがあればエラー終了する",
  )
  parser.add_argument(
      "--allow-over-capacity",
      action="store_true",
      help="デバイス保有台数を超えても出力を許可する（通常はエラー終了）",
  )
  parser.add_argument(
      "--required-devices-pcs",
      type=int,
      default=None,
      help="指定PC台数で効率よく分散した場合の必要デバイス数を算出し、保有台数との不足を明示する",
  )
  parser.add_argument(
      "--baseline-output",
      type=str,
      default=None,
      help="現状保有台数でのスケジュールを別Excelとして保存するパス",
  )

  args = parser.parse_args()

  try:
    tasks, devices, pc_configs = load_input_excel(args.input)
    num_pcs, target_limit_sec, deadline_dt, start_dt, enforce_cap = (
        resolve_pcs_and_validate(
            tasks,
            devices,
            pc_configs,
            args.pcs,
            args.deadline,
            args.start,
            args.strict_config,
        )
    )
    effective_enforce_cap = False if args.allow_over_capacity else True
    group_rows, pc_rows, makespan_sec, warnings = simulate_assignment(
        tasks,
        num_pcs,
        devices,
        pc_configs,
        args.strict_config,
        enforce_device_cap=effective_enforce_cap,
    )
  except ValueError as e:
    print(str(e), file=sys.stderr)
    sys.exit(1)

  for w in warnings:
    print(f"[警告] {w}", file=sys.stderr)

  est_end_dt = start_dt + datetime.timedelta(seconds=makespan_sec)
  print(
      f"タスク数: {len(tasks)}件 / 採用PC台数: {num_pcs}台 / 最短終了所要時間:"
      f" {format_seconds(makespan_sec)} (目安完了日:"
      f" {est_end_dt.strftime('%Y-%m-%d')})"
  )
  if deadline_dt:
    print(
        f"目標完了日: {deadline_dt.strftime('%Y-%m-%d')} "
        f"(上限: {format_seconds(target_limit_sec)})"
    )

  req_dev_rows = None
  req_pc_rows = None
  req_pcs_num = args.required_devices_pcs
  if req_pcs_num is not None and req_pcs_num >= 1:
    req_pc_rows, req_dev_rows, req_mk = compute_required_devices_for_pcs(
        tasks, req_pcs_num, devices
    )
    shortages = [r for r in req_dev_rows if r["shortage"] > 0]
    print(
        f"[必要デバイス試算: PC{req_pcs_num}台] 最短目安:"
        f" {format_seconds(req_mk)} / 不足デバイス: {len(shortages)}件"
    )
    for r in shortages:
      print(
          f"  [不足] {r['device']}: 保有 {r['owned']}台 / 必要 {r['required']}台"
          f" (不足 {r['shortage']}台)",
          file=sys.stderr,
      )

  if args.baseline_output:
    export_output_excel(
        args.baseline_output, group_rows, pc_rows, devices, target_limit_sec
    )
    print(f"現状保有台数スケジュールを保存しました: {args.baseline_output}")

  export_output_excel(
      args.output,
      group_rows,
      pc_rows,
      devices,
      target_limit_sec,
      required_dev_rows=req_dev_rows,
      required_pc_rows=req_pc_rows,
      required_pcs_num=req_pcs_num,
  )
  print(f"スケジュールを出力しました: {args.output}")


if __name__ == "__main__":
  main()
