"""可复核的轮速里程与保养接续内核。

只依赖 Python 标准库。输入是普通 JSON/NDJSON 记录，输出也是普通 dict/list，
方便 CLI、HTTP 或测试直接使用。

设计原则：
* 脉冲只证明轮组转过多少，不直接证明车体移动了多少。
* 支架悬空、Geo 合成位移区间、维修复检区间具有不同证据地位。
* 所有累计值都带 frame/install/boot/时间区间，离线补送后整体重算。
* 无证据是 unknown，不是 0；只有明确证据才能给出 stationary/0。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Iterable

Number = int | float

STATUS_REVIEWED = "reviewed_distance"
STATUS_CORROBORATED = "corroborated_range"
STATUS_CONFLICTED = "conflicted_range"
STATUS_UNCONFIRMED = "movement_unconfirmed"
STATUS_IDLE = "excluded_idle"
STATUS_ATTRIBUTION_ERROR = "attribution_error"
STATUS_NO_EVIDENCE = "no_evidence"
STATUS_PROVEN_STATIONARY = "proven_stationary"

CLEAR_FINDINGS = {
    "resolved",
    "cleared",
    "clear",
    "controlled-slip",
    "ready",
    "ready-after-service",
    "ok",
}
NEGATIVE_FINDINGS = {
    "unresolved",
    "still-slip",
    "repeat-slip",
    "failed",
    "hold",
    "needs-repair",
}


class LedgerError(ValueError):
    """输入资料不满足最基本的可追溯条件。"""


def read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def read_ndjson(path: str | Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    text = Path(path).read_text(encoding="utf-8")
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise LedgerError(f"第 {lineno} 行不是有效 JSON: {exc}") from exc
        if not isinstance(row, dict):
            raise LedgerError(f"第 {lineno} 行必须是 JSON 对象")
        rows.append(row)
    return rows


def continuous_observations(path: str | Path | None = None) -> list[dict[str, Any]]:
    """读取并要求 seq 从 1 连续；这是回放文件格式的约束。"""
    if path is None:
        path = Path(__file__).resolve().parent / "observations.ndjson"
    rows = read_ndjson(path)
    if [r.get("seq") for r in rows] != list(range(1, len(rows) + 1)):
        raise LedgerError("观测序号须连续")
    return rows


def _r(value: float | None) -> float | int | None:
    if value is None:
        return None
    value = round(float(value), 9)
    if abs(value - round(value)) < 1e-9:
        return int(round(value))
    return value


def _sum_range(ranges: Iterable[tuple[Number, Number] | None]) -> tuple[float, float] | None:
    lo = hi = 0.0
    found = False
    for item in ranges:
        if item is None:
            continue
        found = True
        lo += float(item[0])
        hi += float(item[1])
    return (lo, hi) if found else None


def _contains(outer: list[Number] | tuple[Number, Number] | None,
              inner: list[Number] | tuple[Number, Number] | None) -> bool:
    if not outer or not inner or len(outer) != 2 or len(inner) != 2:
        return False
    return float(outer[0]) <= float(inner[0]) and float(inner[1]) <= float(outer[1])


def _overlap(a: list[Number] | tuple[Number, Number] | None,
             b: list[Number] | tuple[Number, Number] | None) -> float:
    if not a or not b or len(a) != 2 or len(b) != 2:
        return 0.0
    return max(0.0, min(float(a[1]), float(b[1])) - max(float(a[0]), float(b[0])))


def _interval(row: dict[str, Any]) -> tuple[Number, Number] | None:
    if "from" in row and "until" in row:
        start, end = row["from"], row["until"]
        if isinstance(start, (int, float)) and isinstance(end, (int, float)):
            return start, end
        return None
    if "covered" in row and isinstance(row["covered"], list) and len(row["covered"]) == 2:
        start, end = row["covered"]
        if isinstance(start, (int, float)) and isinstance(end, (int, float)):
            return start, end
    return None


def _confidence_accepted(row: dict[str, Any], policy: dict[str, Any]) -> bool:
    """没有可信度字段时，保留资料给出的合成区间（与随附 statement 口径一致）。"""
    confidence = row.get("confidence")
    min_numeric = float(policy.get("min_geo_confidence", 0.5))
    if confidence is None:
        return True
    if isinstance(confidence, (int, float)):
        return float(confidence) >= min_numeric
    text = str(confidence).lower()
    if text in {"low", "weak", "untrusted"}:
        return False
    if text in {"medium", "normal", "high", "verified"}:
        return True
    return bool(row.get("trusted", True))


def _counter_delta(row: dict[str, Any], modulus: Number | None) -> tuple[int, bool]:
    start = row.get("start")
    end = row.get("end")
    if not isinstance(start, int) or not isinstance(end, int):
        raise LedgerError("pulse 缺少整数 start/end")
    if end >= start:
        return end - start, False
    if not isinstance(modulus, int) or modulus <= 0:
        raise LedgerError("计数回卷但缺少正整数 modulus")
    # 资料中的单段累计默认至多发生一次可见回卷；如设备知道额外整圈，可用 wraps 给出。
    extra_wraps = int(row.get("extra_wraps", 0))
    return end + modulus - start + extra_wraps * modulus, True


def _distance_row(row: dict[str, Any]) -> tuple[float, float] | None:
    if "distance" in row and isinstance(row["distance"], dict):
        lo = row["distance"].get("min_m")
        hi = row["distance"].get("max_m")
    else:
        lo = row.get("min_m")
        hi = row.get("max_m")
    if isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
        return float(lo), float(hi)
    return None


def _sort_time(row: dict[str, Any]) -> Number:
    for key in ("at", "from"):
        value = row.get(key)
        if isinstance(value, (int, float)):
            return value
    seq = row.get("seq")
    return seq if isinstance(seq, (int, float)) else 0


def _sorted_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda r: (r.get("seq") if isinstance(r.get("seq"), int) else 10**12,
                                      _sort_time(r)))


class FleetLedger:
    """从不可变原始记录重算全部视图。"""

    def __init__(
        self,
        observations: list[dict[str, Any]],
        policy: dict[str, Any] | None = None,
        devices: dict[str, Any] | None = None,
        as_of: Number | None = None,
    ) -> None:
        self.rows = _sorted_rows([dict(r) for r in observations])
        self.policy = policy or {}
        self.devices = devices or {}
        self.by_seq = {r["seq"]: r for r in self.rows if isinstance(r.get("seq"), int)}
        self.horizon = self._infer_horizon()
        self.as_of = self.horizon if as_of is None else as_of
        self.errors: list[dict[str, Any]] = []
        self.installs: dict[str, dict[str, Any]] = {}
        self._index_installs()
        self.frames = sorted({
            r.get("frame") for r in self.rows
            if isinstance(r.get("frame"), (str, int)) and not isinstance(r.get("frame"), bool)
        }, key=str)

    def _infer_horizon(self) -> Number:
        times: list[Number] = []
        for row in self.rows:
            for key in ("at", "from", "until", "arrived"):
                if isinstance(row.get(key), (int, float)):
                    times.append(row[key])
            covered = row.get("covered")
            if isinstance(covered, list):
                times.extend(x for x in covered if isinstance(x, (int, float)))
        return max(times) if times else 0

    # ---------- 基础索引 ----------

    def _err(self, seq: Any, code: str, message: str, **extra: Any) -> None:
        item = {"seq": seq, "code": code, "message": message}
        item.update(extra)
        self.errors.append(item)

    def _index_installs(self) -> None:
        circ = self.policy.get("circumference", {}) if isinstance(self.policy, dict) else {}
        for row in self.rows:
            if row.get("kind") != "mount":
                continue
            seq = row.get("seq")
            iid = row.get("install")
            frame = row.get("frame")
            size = row.get("size")
            scalar_ids = (str, int)
            if (not iid or not frame or not isinstance(iid, scalar_ids) or isinstance(iid, bool)
                    or not isinstance(frame, scalar_ids) or isinstance(frame, bool)):
                self._err(seq, "invalid_mount", "mount 缺少有效的标量 install/frame")
                continue
            circumference = row.get("circumference_m")
            if circumference is None and size:
                circumference = circ.get(size)
            if not isinstance(circumference, (int, float)) or circumference <= 0:
                self._err(seq, "unknown_wheel_size", f"无法确定 install {iid} 的轮径", install=iid)
            record = {
                "install": iid,
                "frame": frame,
                "sensor": row.get("sensor"),
                "size": size,
                "circumference_m": circumference,
                "mount_seq": seq,
                "mounted_at": row.get("at"),
                "removed_at": None,
                "active_interval": [row.get("at"), None],
                "profiles": [],
            }
            old = self.installs.get(iid)
            if old and (old.get("frame") != frame or old.get("sensor") != row.get("sensor")
                        or old.get("size") != size):
                self._err(seq, "install_conflict", f"install {iid} 被重复定义且关系不一致", install=iid)
            else:
                self.installs[iid] = record

        # 同一车体、同一传感器位的后续 mount 闭合前一安装关系。
        current_by_slot: dict[tuple[Any, Any], str] = {}
        for row in sorted(self.rows, key=lambda r: (_sort_time(r), r.get("seq", 0))):
            if row.get("kind") == "mount":
                iid = row.get("install")
                frame = row.get("frame")
                if not isinstance(frame, (str, int)) or isinstance(frame, bool):
                    continue
                sensor = row.get("sensor")
                slot_sensor = sensor if isinstance(sensor, (str, int)) else json.dumps(
                    sensor, ensure_ascii=False, sort_keys=True, default=str
                )
                key = (frame, slot_sensor)
                previous_id = current_by_slot.get(key)
                if previous_id and previous_id != iid and previous_id in self.installs:
                    prev = self.installs[previous_id]
                    prev["removed_at"] = row.get("at")
                    prev["active_interval"] = [prev.get("mounted_at"), row.get("at")]
                current_by_slot[key] = iid
            elif row.get("kind") in {"unmount", "remove"} and row.get("install") in self.installs:
                inst = self.installs[row["install"]]
                inst["removed_at"] = row.get("at")
                inst["active_interval"] = [inst.get("mounted_at"), row.get("at")]

        # 轮径重新录入/变更必须按物理生效时间作用于旧脉冲，不能用新轮径改写旧段。
        profile_kinds = {"wheel_profile", "profile", "wheel_size", "circumference_change"}
        for row in self.rows:
            if row.get("kind") not in profile_kinds or not row.get("install"):
                continue
            iid = row["install"]
            if iid not in self.installs:
                self._err(row.get("seq"), "unknown_install", "轮径资料引用未知 install", install=iid)
                continue
            size = row.get("size")
            circumference = row.get("circumference_m", row.get("circumference"))
            if circumference is None and size:
                circumference = circ.get(size)
            if not isinstance(circumference, (int, float)) or circumference <= 0:
                self._err(row.get("seq"), "unknown_wheel_size", "轮径变更缺少可识别 size/circumference_m")
                continue
            at = row.get("at", row.get("from"))
            self.installs[iid]["profiles"].append({
                "at": at,
                "size": size,
                "circumference_m": float(circumference),
                "seq": row.get("seq"),
            })
        for inst in self.installs.values():
            inst["profiles"].sort(key=lambda p: ((p.get("at") is None), p.get("at") or 0, p.get("seq") or 0))

    def _circumference_for(
        self, install: dict[str, Any], interval: tuple[Number, Number] | None, row: dict[str, Any]
    ) -> tuple[float | None, list[dict[str, Any]]]:
        """返回该脉冲段应使用的轮径及可能的区间内变更冲突。"""
        conflicts: list[dict[str, Any]] = []
        if isinstance(row.get("circumference_m"), (int, float)):
            return float(row["circumference_m"]), conflicts
        profiles = install.get("profiles") or []
        if not profiles:
            value = install.get("circumference_m")
            return (float(value) if isinstance(value, (int, float)) else None), conflicts
        if interval is None:
            latest = profiles[-1]
            return latest["circumference_m"], conflicts

        start = float(interval[0])
        effective = None
        for profile in profiles:
            at = profile.get("at")
            if at is None or float(at) <= start:
                effective = profile
        if effective is None:
            value = install.get("circumference_m")
            return (float(value) if isinstance(value, (int, float)) else None), conflicts
        for profile in profiles:
            at = profile.get("at")
            if at is not None and float(interval[0]) < float(at) < float(interval[1]):
                conflicts.append({
                    "code": "circumference_changed_inside_pulse_span",
                    "seq": row.get("seq"),
                    "effective_profiles": [effective, profile],
                    "message": "轮径在同一累计脉冲区间内变更，缺少分时段计数，不能唯一换算",
                })
        return effective["circumference_m"], conflicts

    def _modulus_for(self, row: dict[str, Any], install: dict[str, Any] | None) -> Number | None:
        if isinstance(row.get("modulus"), int):
            return row["modulus"]
        device = self.devices.get(row.get("device"), {})
        if isinstance(device.get("modulus"), int):
            return device["modulus"]
        sensor = (install or {}).get("sensor")
        sensor_device = self.devices.get(sensor, {}) if sensor else {}
        if isinstance(sensor_device.get("modulus"), int):
            return sensor_device["modulus"]
        return None

    # ---------- 证据查询 ----------

    def _related(self, frame: Any, kind: str, install: str | None = None) -> list[dict[str, Any]]:
        out = []
        for row in self.rows:
            if row.get("kind") != kind or row.get("frame") != frame:
                continue
            if install is not None and row.get("install") is not None and row.get("install") != install:
                continue
            out.append(row)
        return out

    def _matching_review(
        self, frame: Any, install: str | None, interval: tuple[Number, Number] | None
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        matches: list[dict[str, Any]] = []
        for review in self._related(frame, "review", install):
            if install is not None and review.get("install") not in (None, install):
                continue
            covered = review.get("covered")
            if interval is None:
                continue
            if covered is not None and not _contains(covered, interval):
                continue
            if review.get("location") is not None and review.get("order_location") is not None:
                if review.get("location") != review.get("order_location"):
                    continue
            matches.append(review)
        if not matches:
            return None, []
        # 同一范围若有多条复检，seq/时间最晚者代表最新核定；全部引用仍保留。
        matches.sort(key=lambda r: (r.get("seq", 0), r.get("at", 0)))
        return matches[-1], matches

    def _stand_coverage(self, frame: Any, interval: tuple[Number, Number] | None) -> dict[str, Any]:
        result = {"fully_raised_by": None, "partial": [], "raised": False, "proven_stationary": False}
        if interval is None:
            return result
        length = float(interval[1]) - float(interval[0])
        for row in self._related(frame, "support"):
            stand_interval = _interval(row)
            if row.get("raised") is not True or not stand_interval:
                continue
            overlap = _overlap(stand_interval, interval)
            if overlap <= 0:
                continue
            result["raised"] = True
            result["partial"].append({"seq": row.get("seq"), "overlap": _r(overlap)})
            if _contains(stand_interval, interval):
                result["fully_raised_by"] = row
                result["proven_stationary"] = True
        if result["fully_raised_by"]:
            result["partial"] = []
        elif length > 0 and result["partial"]:
            total = sum(float(x["overlap"]) for x in result["partial"])
            if total + 1e-9 >= length:
                # 多个支架区间拼满整个脉冲区间，也足以证明全程悬空。
                result["proven_stationary"] = True
                result["fully_raised_by"] = {"seq": [x["seq"] for x in result["partial"]]}
        return result

    def _geo_evidence(
        self, frame: Any, interval: tuple[Number, Number] | None
    ) -> list[dict[str, Any]]:
        out = []
        for row in self._related(frame, "distance"):
            gi = _interval(row)
            if not gi or interval is None:
                continue
            if _contains(gi, interval) or _contains(interval, gi) or _overlap(gi, interval) > 0:
                item = dict(row)
                item["full_cover"] = _contains(gi, interval)
                item["exact"] = (interval is not None and float(gi[0]) == float(interval[0])
                                 and float(gi[1]) == float(interval[1]))
                item["range"] = _distance_row(row)
                item["accepted"] = _confidence_accepted(row, self.policy)
                out.append(item)
        return out

    def _slip_evidence(
        self, frame: Any, install: str | None, interval: tuple[Number, Number] | None
    ) -> list[dict[str, Any]]:
        out = []
        for row in self._related(frame, "slip", install):
            si = _interval(row)
            if interval is None or not si or _overlap(si, interval) > 0:
                out.append(row)
        return out

    # ---------- 脉冲段 ----------

    def pulse_segments(self, frame: Any | None = None) -> list[dict[str, Any]]:
        segments: list[dict[str, Any]] = []
        for row in self.rows:
            if row.get("kind") != "pulse":
                continue
            if frame is not None and row.get("frame") != frame:
                continue
            segments.append(self.classify_pulse(row))
        return segments

    def classify_pulse(self, row: dict[str, Any]) -> dict[str, Any]:
        seq = row.get("seq")
        iid = row.get("install")
        frame = row.get("frame")
        interval = _interval(row)
        install = self.installs.get(iid) if isinstance(iid, (str, int)) and iid else None
        if install and frame is None:
            frame = install.get("frame")

        seg: dict[str, Any] = {
            "seq": seq,
            "device": row.get("device"),
            "frame": frame,
            "install": iid,
            "boot": row.get("boot"),
            "interval": list(interval) if interval else None,
            "arrived": row.get("arrived"),
            "counter": None,
            "pulses": None,
            "circumference_m": (install or {}).get("circumference_m"),
            "wheel_distance_m": None,
            "shift_refs": [],
            "status": None,
            "movement_status": "unknown",
            "effective_m": None,
            "proven_lower_m": None,
            "possible_upper_m": None,
            "stationary_proven": False,
            "evidence_refs": [],
            "conflicts": [],
            "missing_evidence": [],
            "notes": [],
        }

        if not iid or install is None:
            seg["status"] = STATUS_ATTRIBUTION_ERROR
            seg["missing_evidence"].append("unknown_install")
            self._err(seq, "unknown_install", "pulse 引用了未知 install", install=iid)
            return seg
        if frame != install.get("frame"):
            seg["conflicts"].append({
                "code": "frame_install_mismatch",
                "message": f"记录车体 {frame} 与 install 所属 {install.get('frame')} 不一致",
            })
            seg["status"] = STATUS_ATTRIBUTION_ERROR
            return seg
        active = install.get("active_interval") or [install.get("mounted_at"), install.get("removed_at")]
        if interval and active and active[0] is not None and float(interval[1]) <= float(active[0]):
            seg["conflicts"].append({
                "code": "pulse_before_install",
                "message": "脉冲区间早于安装生效时间；若 install 标识无误则资料冲突",
            })
        if interval and active and len(active) == 2 and active[1] is not None and float(interval[0]) >= float(active[1]):
            seg["conflicts"].append({
                "code": "pulse_after_removal",
                "message": "脉冲区间晚于安装解除时间；旧 install 不能继续归属",
            })
        if row.get("boot") is None:
            seg["missing_evidence"].append("boot_id")

        try:
            modulus = self._modulus_for(row, install)
            pulses, wrapped = _counter_delta(row, modulus)
        except LedgerError as exc:
            seg["status"] = STATUS_ATTRIBUTION_ERROR
            seg["missing_evidence"].append("counter_unusable")
            seg["conflicts"].append({"code": "counter_error", "message": str(exc)})
            self._err(seq, "counter_error", str(exc))
            return seg

        circ, circ_conflicts = self._circumference_for(install, interval, row)
        seg["circumference_m"] = circ
        seg["conflicts"].extend(circ_conflicts)
        seg["counter"] = {
            "start": row.get("start"),
            "end": row.get("end"),
            "modulus": modulus,
            "wrapped": wrapped,
        }
        seg["pulses"] = pulses
        if isinstance(circ, (int, float)) and not circ_conflicts:
            seg["wheel_distance_m"] = _r(pulses * float(circ))
        elif isinstance(circ, (int, float)) and circ_conflicts:
            # 轮径在段内变化时，单一轮径值只用于展示，不能作为可靠候选上界。
            seg["wheel_distance_m"] = None
            seg["possible_upper_m"] = None
            seg["missing_evidence"].append("split_counter_at_wheel_size_change")

        # 所属班次（只标注；距离聚合时再处理跨班边界）。
        for shift in self._related(frame, "shift"):
            si = _interval(shift)
            if si and interval and _overlap(si, interval) > 0:
                seg["shift_refs"].append(shift.get("ref"))

        stand = self._stand_coverage(frame, interval)
        geo = self._geo_evidence(frame, interval)
        slips = self._slip_evidence(frame, iid, interval)
        review, all_reviews = self._matching_review(frame, iid, interval)
        seg["evidence_refs"] = [g.get("seq") for g in geo if g.get("seq") is not None]
        seg["evidence_refs"] += [r.get("seq") for r in all_reviews if r.get("seq") is not None]
        if stand.get("fully_raised_by"):
            source = stand["fully_raised_by"]
            if isinstance(source, dict):
                seg["evidence_refs"].append(source.get("seq"))
            else:
                seg["evidence_refs"].extend(source.get("seq", []))
        seg["evidence_refs"] = sorted({x for x in seg["evidence_refs"] if isinstance(x, int)})

        wheel = seg["wheel_distance_m"]
        geo_aligned = [g for g in geo if g.get("exact") and g.get("range")]
        accepted_geo = [g for g in geo_aligned if g.get("accepted")]
        non_aligned_geo = [g for g in geo if not g.get("exact") and g.get("range")]
        if non_aligned_geo:
            seg["notes"].append("存在相交但端点不一致的 geo 区间；不把其总量直接并入本脉冲段，已单列核对")

        # 1) 全程被举起：明确空转，0 是已证实值，不是“算不出”。
        if stand["proven_stationary"]:
            seg["status"] = STATUS_IDLE
            seg["movement_status"] = "proven_suspended_or_stationary"
            seg["stationary_proven"] = True
            seg["effective_m"] = {"min": 0, "max": 0, "basis": "stand"}
            seg["proven_lower_m"] = 0
            seg["possible_upper_m"] = 0
            if geo_aligned or (review and _distance_row(review)):
                seg["conflicts"].append({
                    "code": "movement_while_stand_raised",
                    "message": "支架证明悬空，但位移证据给出非零距离；保留冲突并不计使用量",
                })
            return seg

        # 2) 复检给出覆盖该 install+时间区间的物理核定距离。
        # 恢复资格可以按“包含”判断；距离总量只在 covered 与累计段同界时直接归段，
        # 更宽/更窄的 covered 会作为独立证据区间，避免把整段距离错配。
        review_range = _distance_row(review) if review else None
        review_exact = bool(review and review_range and _interval(review) == interval)
        if review and review_range and review_exact:
            seg["status"] = STATUS_REVIEWED
            seg["movement_status"] = "reviewed_actual_distance"
            seg["effective_m"] = {
                "min": _r(review_range[0]),
                "max": _r(review_range[1]),
                "basis": f"review:{review.get('seq')}",
            }
            seg["proven_lower_m"] = _r(review_range[0])
            seg["possible_upper_m"] = _r(review_range[1])
            if wheel is not None and (float(wheel) < review_range[0] - 1e-6 or
                                      float(wheel) > review_range[1] + 1e-6):
                seg["conflicts"].append({
                    "code": "wheel_review_difference",
                    "wheel_distance_m": wheel,
                    "review_m": [_r(review_range[0]), _r(review_range[1])],
                    "message": "轮速换算与复检距离不一致；以复检物理证据为准",
                })
            return seg

        # 3) Geo 合成车体位移区间。
        if accepted_geo:
            # 多个完整覆盖区间时取交集作为可同时成立的范围；若不相交则保留冲突。
            lo = max(float(g["range"][0]) for g in accepted_geo)
            hi = min(float(g["range"][1]) for g in accepted_geo)
            if lo > hi + 1e-9:
                seg["status"] = STATUS_CONFLICTED
                seg["proven_lower_m"] = _r(max(float(g["range"][0]) for g in accepted_geo))
                seg["possible_upper_m"] = _r(min(float(g["range"][1]) for g in accepted_geo))
                seg["missing_evidence"].append("non_overlapping_geo_ranges")
                seg["conflicts"].append({"code": "geo_ranges_do_not_overlap"})
                return seg

            wheel_in_range = wheel is not None and lo - 1e-6 <= float(wheel) <= hi + 1e-6
            has_slip = bool(slips)
            low_conf = [g for g in geo_aligned if not g.get("accepted")]
            if low_conf:
                seg["conflicts"].append({"code": "low_confidence_geo", "refs": [g.get("seq") for g in low_conf]})

            if wheel_in_range and not has_slip and not low_conf:
                seg["status"] = STATUS_CORROBORATED
                seg["movement_status"] = "actual_distance_supported"
                seg["effective_m"] = {"min": _r(lo), "max": _r(hi), "basis": "geo+pulse"}
                seg["proven_lower_m"] = _r(lo)
                seg["possible_upper_m"] = _r(hi)
                return seg

            # 有轮速/位移冲突或打滑标记：Geo 下界仍是可证明下界，上界只是可用区间。
            seg["status"] = STATUS_CONFLICTED
            seg["movement_status"] = "actual_movement_partially_proven"
            seg["proven_lower_m"] = _r(lo)
            seg["possible_upper_m"] = _r(hi)
            seg["effective_m"] = None
            if wheel is not None and not wheel_in_range:
                seg["conflicts"].append({
                    "code": "wheel_geo_conflict",
                    "wheel_distance_m": wheel,
                    "geo_m": [_r(lo), _r(hi)],
                    "message": "轮速换算落在车体位移区间外，可能打滑/拖滑或资料有误",
                })
            if has_slip:
                seg["conflicts"].append({"code": "slip_reported", "refs": [s.get("seq") for s in slips]})
                seg["missing_evidence"].append("matching_review")
            if low_conf:
                seg["missing_evidence"].append("higher_confidence_geo_or_review")
            return seg

        untrusted_geo = [g for g in geo_aligned if not g.get("accepted")]
        if untrusted_geo and not accepted_geo:
            g = untrusted_geo[0]
            rng = g["range"]
            seg["status"] = STATUS_UNCONFIRMED
            seg["possible_upper_m"] = _r(rng[1] if rng else wheel)
            seg["missing_evidence"].append("trusted_geo_or_review")
            seg["conflicts"].append({"code": "untrusted_geo"})
            return seg

        # 4) 只有脉冲：轮组转动可精确换算，但车体真实位移未被证实。
        seg["status"] = STATUS_UNCONFIRMED
        seg["movement_status"] = "wheel_rotation_only"
        seg["proven_lower_m"] = None
        seg["possible_upper_m"] = wheel
        seg["missing_evidence"].append("independent_distance_evidence")
        if stand["raised"] and not stand["proven_stationary"]:
            seg["missing_evidence"].append("complete_stand_coverage")
            seg["notes"].append("支架只覆盖部分区间，无法把整段脉冲安全拆成悬空/行驶距离")
        return seg

    def counter_chains(self, frame: Any | None = None) -> list[dict[str, Any]]:
        """核对同一 install+boot 下的累计计数链，避免换设备/重启后误链接。"""
        groups: dict[tuple[Any, Any, Any], list[dict[str, Any]]] = {}
        for seg in self.pulse_segments(frame):
            boot = seg.get("boot")
            if not isinstance(boot, (str, int, type(None))):
                boot = json.dumps(boot, ensure_ascii=False, sort_keys=True, default=str)
            key = (seg.get("frame"), seg.get("install"), boot)
            groups.setdefault(key, []).append(seg)
        chains = []
        for (bike, install, boot), segs in groups.items():
            segs.sort(key=lambda s: ((s.get("interval") or [None, None])[0] or 0, s.get("seq") or 0))
            links = []
            continuous = True
            for prev, nxt in zip(segs, segs[1:]):
                prev_end = (prev.get("counter") or {}).get("end")
                next_start = (nxt.get("counter") or {}).get("start")
                ok = prev_end == next_start
                continuous = continuous and ok
                links.append({"from_seq": prev.get("seq"), "to_seq": nxt.get("seq"),
                              "end": prev_end, "start": next_start, "continuous": ok})
            chains.append({
                "frame": bike,
                "install": install,
                "boot": boot,
                "segment_seqs": [s.get("seq") for s in segs],
                "continuous": continuous,
                "links": links,
            })
        return chains

    # ---------- 可聚合证据账户 ----------

    def accounts(self, frame: Any | None = None) -> list[dict[str, Any]]:
        """返回按物理区间融合后的距离账户。

        pulse 段已经融合同界 geo/review；这里补入没有对应 pulse 的独立位移/复检区间，
        避免“没有轮速行就把 geo 证实的车体移动漏掉”。端点不一致的相交区间不强行分摊。
        """
        pulse_accounts = self.pulse_segments(frame)
        represented_intervals = {tuple(p["interval"]) for p in pulse_accounts if p.get("interval")}
        groups: dict[tuple[Any, tuple[Number, Number]], list[dict[str, Any]]] = {}
        for row in self.rows:
            if row.get("kind") not in {"distance", "review"} or not _distance_row(row):
                continue
            if frame is not None and row.get("frame") != frame:
                continue
            interval = _interval(row)
            if not interval:
                continue
            key = (row.get("install"), (interval[0], interval[1]))
            if (interval[0], interval[1]) in represented_intervals:
                continue
            groups.setdefault(key, []).append(row)

        extras: list[dict[str, Any]] = []
        for (install, interval), rows in groups.items():
            reviews = [r for r in rows if r.get("kind") == "review"]
            geos = [r for r in rows if r.get("kind") == "distance"]
            basis = reviews[-1] if reviews else None
            rng = _distance_row(basis) if basis else None
            status = STATUS_REVIEWED if basis and rng else STATUS_CORROBORATED
            accepted = True
            if basis is None:
                usable = [g for g in geos if _confidence_accepted(g, self.policy)]
                if not usable:
                    accepted = False
                    status = STATUS_UNCONFIRMED
                    if geos:
                        rng = _distance_row(geos[0])
                else:
                    lo = max(float(_distance_row(g)[0]) for g in usable)
                    hi = min(float(_distance_row(g)[1]) for g in usable)
                    rng = (lo, hi) if lo <= hi + 1e-9 else (
                        max(float(_distance_row(g)[0]) for g in usable),
                        min(float(_distance_row(g)[1]) for g in usable),
                    )
            shift_refs = [s.get("ref") for s in self._related(frame, "shift")
                          if _overlap(_interval(s), interval) > 0] if frame is not None else []
            extras.append({
                "seq": (basis or rows[-1]).get("seq"),
                "source_seqs": [r.get("seq") for r in rows],
                "source": "review" if basis else "geo",
                "device": (basis or rows[-1]).get("device"),
                "frame": (basis or rows[-1]).get("frame"),
                "install": install,
                "boot": None,
                "interval": [interval[0], interval[1]],
                "shift_refs": shift_refs,
                "status": status if accepted else STATUS_UNCONFIRMED,
                "effective_m": {"min": _r(rng[0]), "max": _r(rng[1]),
                                "basis": f"{'review' if basis else 'geo'}:{(basis or rows[-1]).get('seq')}"}
                if rng and accepted and status != STATUS_CONFLICTED else None,
                "proven_lower_m": _r(rng[0]) if rng and accepted else None,
                "possible_upper_m": _r(rng[1]) if rng else None,
                "stationary_proven": False,
                "wheel_distance_m": None,
                "missing_evidence": [] if accepted else ["trusted_geo_or_review"],
                "conflicts": [] if accepted else [{"code": "untrusted_geo"}],
                "evidence_refs": [r.get("seq") for r in rows],
            })

        accounts = pulse_accounts + extras
        # 标记端点不同但物理时间相交的账户；这类区间不能被简单相加。
        for i, left in enumerate(accounts):
            li = left.get("interval")
            if not li:
                continue
            for right in accounts[i + 1:]:
                ri = right.get("interval")
                if not ri or left.get("frame") != right.get("frame"):
                    continue
                if tuple(li) == tuple(ri):
                    continue
                if _overlap(li, ri) > 0:
                    left.setdefault("overlapping_account_seqs", []).append(right.get("seq"))
                    right.setdefault("overlapping_account_seqs", []).append(left.get("seq"))
        return accounts

    # ---------- 班次 ----------

    def shifts(self, frame: Any | None = None) -> list[dict[str, Any]]:
        out = []
        for row in self.rows:
            if row.get("kind") != "shift":
                continue
            if frame is not None and row.get("frame") != frame:
                continue
            out.append(self.classify_shift(row))
        return out

    def classify_shift(self, shift: dict[str, Any]) -> dict[str, Any]:
        ref = shift.get("ref") or shift.get("id")
        frame = shift.get("frame")
        interval = _interval(shift)
        accounts = [p for p in self.accounts(frame) if ref in p.get("shift_refs", [])]
        inside = [p for p in accounts if _contains(interval, p.get("interval"))]
        boundary = [p for p in accounts if p not in inside]

        effective_ranges = []
        proven_lower = 0.0
        possible_upper = 0.0
        upper_complete = True
        has_any_distance_evidence = False
        pending_segments = []
        excluded_idle = []
        conflicts = []
        wheel_total = 0.0
        idle_wheel = 0.0

        for p in inside:
            if p.get("pulses") is not None and p.get("wheel_distance_m") is not None:
                wheel_total += float(p["wheel_distance_m"])
                if p["status"] == STATUS_IDLE:
                    idle_wheel += float(p["wheel_distance_m"])
            if p.get("overlapping_account_seqs"):
                upper_complete = False
                conflicts.append({
                    "code": "overlapping_intervals_not_summed",
                    "seqs": [p.get("seq"), *p["overlapping_account_seqs"]],
                    "message": "相交区间的总量不能按事件或条数相加；需补端点/分摊证据",
                })
            if p["status"] == STATUS_IDLE:
                excluded_idle.append(p["seq"])
                effective_ranges.append((0, 0))
                continue
            if p.get("effective_m"):
                has_any_distance_evidence = True
                effective_ranges.append((p["effective_m"]["min"], p["effective_m"]["max"]))
            if p.get("proven_lower_m") is not None:
                proven_lower += float(p["proven_lower_m"])
                has_any_distance_evidence = True
            if p.get("possible_upper_m") is not None:
                possible_upper += float(p["possible_upper_m"])
            else:
                upper_complete = False
            if p["status"] in (STATUS_UNCONFIRMED, STATUS_CONFLICTED):
                pending_segments.append({
                    "seq": p["seq"],
                    "status": p["status"],
                    "wheel_distance_m": p.get("wheel_distance_m"),
                    "proven_lower_m": p.get("proven_lower_m"),
                    "possible_upper_m": p.get("possible_upper_m"),
                    "missing_evidence": p.get("missing_evidence"),
                })
            conflicts.extend(p.get("conflicts", []))

        verified = _sum_range(effective_ranges)
        statements = [self.verify_statement(r) for r in self.rows
                      if r.get("kind") == "statement" and r.get("shift") == ref]
        correction = self._shift_correction(ref, statements, inside)

        if not inside and not any(s.get("shift") == ref for s in self.rows if s.get("kind") == "statement"):
            status = STATUS_NO_EVIDENCE
        elif verified is not None and not pending_segments and not boundary:
            status = "verified"
        elif verified is not None:
            status = "partially_verified"
        else:
            status = STATUS_UNCONFIRMED

        # 全班被 raised stand 明确覆盖且没有非零距离证据 -> proven stationary。
        stationary = False
        zero_verified = verified is not None and abs(verified[0]) < 1e-9 and abs(verified[1]) < 1e-9
        if zero_verified and not pending_segments:
            stationary = True
        if interval:
            stand = self._stand_coverage(frame, interval)
            if stand["proven_stationary"] and (not verified or zero_verified):
                stationary = True

        if interval and float(self.as_of) < float(interval[0]):
            schedule = "upcoming"
            if status == STATUS_NO_EVIDENCE:
                status = "scheduled"
        elif interval and float(self.as_of) < float(interval[1]):
            schedule = "in_progress"
            if status == STATUS_NO_EVIDENCE:
                status = "in_progress"
        else:
            schedule = "ended"
        if stationary and schedule == "ended":
            status = STATUS_PROVEN_STATIONARY
        complete = (
            not pending_segments and not boundary
            and not any(c.get("code") == "overlapping_intervals_not_summed" for c in conflicts)
            and status != STATUS_NO_EVIDENCE
        )
        evidence_complete = complete if schedule == "ended" else None

        return {
            "ref": ref,
            "frame": frame,
            "interval": list(interval) if interval else None,
            "rider": shift.get("rider"),
            "crew": shift.get("crew") or shift.get("team"),
            "source_seq": shift.get("seq"),
            "schedule": schedule,
            "as_of": _r(self.as_of),
            "status": status,
            "stationary_proven": stationary,
            "verified_m": {"min": _r(verified[0]), "max": _r(verified[1])} if verified else None,
            "proven_lower_m": _r(proven_lower) if has_any_distance_evidence else None,
            "possible_upper_m": _r(possible_upper) if upper_complete and inside else None,
            "wheel_recorded_m": _r(wheel_total - idle_wheel),
            "wheel_rotation_total_m": _r(wheel_total),
            "excluded_idle_wheel_m": _r(idle_wheel),
            "pulse_seqs": [p["seq"] for p in inside if p.get("pulses") is not None],
            "account_seqs": [p["seq"] for p in inside],
            "boundary_segments": [p["seq"] for p in boundary],
            "excluded_idle_seqs": excluded_idle,
            "pending_segments": pending_segments,
            "statements": statements,
            "correction": correction,
            "conflicts": conflicts,
            "evidence_complete": evidence_complete,
            "reconciliation_due": schedule == "ended" and not complete,
        }

    def _shift_correction(
        self, ref: Any, statements: list[dict[str, Any]], segments: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        if not statements:
            return None
        latest = statements[-1]
        verified_ranges = [(p["effective_m"]["min"], p["effective_m"]["max"])
                           for p in segments if p.get("effective_m")]
        verified = _sum_range(verified_ranges)
        pending_max = 0.0
        pending = []
        for p in segments:
            if p.get("effective_m"):
                continue
            if p.get("possible_upper_m") is not None:
                pending_max += float(p["possible_upper_m"])
                pending.append(p["seq"])
        possible = None
        if verified:
            possible = (verified[0], verified[1] + pending_max)
        changed = (
            latest.get("claimed_m") is None
            or verified is None
            or abs(float(latest["claimed_m"][0]) - verified[0]) > 1e-6
            or abs(float(latest["claimed_m"][1]) - verified[1]) > 1e-6
            or bool(pending)
        )
        if not changed:
            return None
        return {
            "shift": ref,
            "original_statement_seq": latest.get("seq"),
            "original_confirmed_m": latest.get("claimed_m"),
            "faithful_to_original_refs": latest.get("matches"),
            "current_verified_m": {"min": _r(verified[0]), "max": _r(verified[1])} if verified else None,
            "pending_segment_seqs": pending,
            "possible_range_including_pending_m": {
                "min": _r(possible[0]), "max": _r(possible[1])
            } if possible else None,
            "note": "原始 statement 作为已发出凭据保留；本对象是按后续复检/补送记录重算的更正依据",
        }

    # ---------- Statement 独立核对 ----------

    def verify_statement(self, row: dict[str, Any]) -> dict[str, Any]:
        seq = row.get("seq")
        refs = row.get("refs", [])
        claimed = (row.get("min_m"), row.get("max_m"))
        result: dict[str, Any] = {
            "seq": seq,
            "shift": row.get("shift"),
            "frame": row.get("frame"),
            "at": row.get("at"),
            "claimed_m": [_r(claimed[0]), _r(claimed[1])] if None not in claimed else None,
            "recomputed_m": None,
            "matches": False,
            "faithful_to_refs": False,
            "reference_checks": [],
            "basis_refs": [],
            "omitted_relevant_evidence": [],
        }
        if not isinstance(refs, list) or not refs:
            result["error"] = "refs 必须是非空数组"
            return result

        ranges: list[tuple[float, float]] = []
        wheel_only: list[float] = []
        for ref in refs:
            ref_row = self.by_seq.get(ref)
            check = {"ref": ref, "exists": ref_row is not None}
            if not ref_row:
                check["error"] = "引用不存在"
                result["reference_checks"].append(check)
                continue
            if isinstance(seq, int) and isinstance(ref, int) and ref >= seq:
                check["error"] = "引用必须早于 statement"
            if ref_row.get("frame") not in (None, row.get("frame")):
                check["error"] = "引用车体不一致"
            result["reference_checks"].append(check)

            rng = _distance_row(ref_row)
            if ref_row.get("kind") in {"distance", "review"} and rng:
                ranges.append(rng)
                result["basis_refs"].append(ref)
            elif ref_row.get("kind") == "pulse":
                # 用全量 install/master data 换算该引用脉冲；仅用于无 geo 时的候选核对。
                classified = self.classify_pulse(ref_row)
                if classified.get("wheel_distance_m") is not None:
                    wheel_only.append(float(classified["wheel_distance_m"]))

        if ranges:
            total = _sum_range(ranges)
        elif wheel_only:
            total = (sum(wheel_only), sum(wheel_only))
            result["wheel_only_basis"] = True
        else:
            total = None
        result["recomputed_m"] = [_r(total[0]), _r(total[1])] if total else None
        result["faithful_to_refs"] = (
            total is not None
            and result["claimed_m"] is not None
            and abs(total[0] - float(claimed[0])) < 1e-6
            and abs(total[1] - float(claimed[1])) < 1e-6
            and not any("error" in c for c in result["reference_checks"])
        )
        result["matches"] = result["faithful_to_refs"]

        # 找出同班次/同区间但 statement 未引用的后续或同期关键证据。
        stmt_shift = row.get("shift")
        shift = next((s for s in self.rows if s.get("kind") == "shift" and s.get("ref") == stmt_shift), None)
        if shift:
            si = _interval(shift)
            for other in self.rows:
                if other.get("seq") == seq or other.get("seq") in refs:
                    continue
                if other.get("frame") != row.get("frame"):
                    continue
                oi = _interval(other)
                if oi and si and _overlap(oi, si) > 0 and other.get("kind") in {
                    "pulse", "distance", "slip", "review", "support"
                }:
                    # 只提示在 statement 之前已经存在却未引用的记录；后续记录属于更正而非遗漏。
                    if not isinstance(seq, int) or not isinstance(other.get("seq"), int) or other["seq"] < seq:
                        result["omitted_relevant_evidence"].append(other["seq"])
        return result

    # ---------- 打滑/维修单 ----------

    def service_orders(self, frame: Any | None = None) -> list[dict[str, Any]]:
        orders: list[dict[str, Any]] = []

        # 显式维修单。
        for row in self.rows:
            if row.get("kind") not in {"work_order", "order", "repair_order"}:
                continue
            if frame is not None and row.get("frame") != frame:
                continue
            orders.append(self._classify_order(row))

        # 由 slip 记录派生可追溯的复检案件。
        existing_slip_sources = {o.get("source_slip_seq") for o in orders}
        for row in self.rows:
            if row.get("kind") != "slip":
                continue
            if frame is not None and row.get("frame") != frame:
                continue
            if row.get("seq") in existing_slip_sources:
                continue
            synthetic = {
                "seq": None,
                "id": row.get("order_id") or f"SLIP-{row.get('frame')}-{row.get('seq')}",
                "kind": "work_order",
                "device": "ledger",
                "at": row.get("at") or row.get("from"),
                "frame": row.get("frame"),
                "install": row.get("install"),
                "issue": "slip_check",
                "source_slip_seq": row.get("seq"),
                "interval": _interval(row),
                "location": row.get("location"),
            }
            orders.append(self._classify_order(synthetic, slip_row=row))
        return orders

    def _classify_order(self, order: dict[str, Any], slip_row: dict[str, Any] | None = None) -> dict[str, Any]:
        frame = order.get("frame")
        install = order.get("install")
        interval = order.get("interval") or _interval(order)
        issue = order.get("issue") or order.get("kind")
        order_id = order.get("id") or order.get("order_id") or f"ORDER-{order.get('seq')}"
        result = {
            "id": order_id,
            "source_seq": order.get("seq"),
            "source_slip_seq": order.get("source_slip_seq") or (slip_row or {}).get("seq"),
            "frame": frame,
            "install": install,
            "issue": issue,
            "interval": list(interval) if interval else None,
            "location": order.get("location"),
            "status": order.get("status", "open"),
            "opened_at": order.get("at"),
            "matching_review_seq": None,
            "restored_scope": None,
            "threshold": None,
            "notes": [],
        }

        # 阈值只使用可核定距离，不使用脉冲换算值触发。
        threshold = (self.policy.get("maintenance", {}) or {}).get("slip_check_threshold_m")
        if threshold is not None and interval:
            reviews = self._related(frame, "review", install)
            matching = [r for r in reviews if _contains(r.get("covered"), interval)
                        and (r.get("install") in (None, install))]
            rng = _distance_row(matching[-1]) if matching else None
            if rng is None:
                geo = [g for g in self._geo_evidence(frame, interval) if g.get("full_cover") and _distance_row(g)]
                if geo:
                    rng = _distance_row(geo[0])
            pulse = next((p for p in self.pulse_segments(frame)
                          if p.get("install") == install and _contains(interval, p.get("interval"))), None)
            result["threshold"] = {
                "threshold_m": threshold,
                "evidence_distance_m": [_r(rng[0]), _r(rng[1])] if rng else None,
                "raw_wheel_distance_m": (pulse or {}).get("wheel_distance_m") if pulse else None,
                "crossed_by_evidence": bool(rng and max(rng) >= float(threshold) - 1e-9),
                "raw_count_crosses": bool(pulse and pulse.get("wheel_distance_m") is not None
                                          and float(pulse["wheel_distance_m"]) >= float(threshold) - 1e-9),
            }
            if result["threshold"]["raw_count_crosses"] and not result["threshold"]["crossed_by_evidence"]:
                result["notes"].append("脉冲换算达到阈值，但车体证据未达到；不得按计数抬高保养量")

        # 显式 closed 状态或匹配复检。
        if str(result["status"]).lower() in {"closed", "resolved", "done", "cancelled"}:
            result["status"] = "closed"
            return result

        matching_review = None
        for review in self._related(frame, "review", install):
            if order.get("review_seq") and review.get("seq") != order.get("review_seq"):
                continue
            if order.get("resolves") and order_id not in review.get("resolves", []):
                # 允许显式 resolves，但不要求；物理范围匹配仍可关闭。
                pass
            same_location = (review.get("location") or None) == (order.get("location") or None)
            covers = interval is None or (review.get("covered") and _contains(review.get("covered"), interval))
            explicit = order_id in (review.get("resolves") or [])
            if same_location and (explicit or (install is not None and review.get("install") == install and covers)):
                if review.get("finding") in NEGATIVE_FINDINGS:
                    result["status"] = "recheck_failed"
                    result["matching_review_seq"] = review.get("seq")
                else:
                    matching_review = review
        if matching_review:
            result["status"] = "closed_after_recheck"
            result["matching_review_seq"] = matching_review.get("seq")
            result["restored_scope"] = {
                "frame": matching_review.get("frame"),
                "install": matching_review.get("install"),
                "location": matching_review.get("location"),
                "covered": matching_review.get("covered"),
                "finding": matching_review.get("finding"),
            }
        elif result["status"] == "open":
            result["status"] = "awaiting_recheck" if issue == "slip_check" else "open"
        return result

    # ---------- 保养周期 ----------

    def maintenance_cycles(self, frame: Any) -> list[dict[str, Any]]:
        maint = self.policy.get("maintenance", {}) or {}
        limit = maint.get("limit_m")
        raw_previous = self.policy.get("previous", {}) or {}
        previous_records = raw_previous if isinstance(raw_previous, list) else [raw_previous]
        previous_records += self.policy.get("previous_services", []) or []
        cycles: list[dict[str, Any]] = []

        matching_previous = [
            p for p in previous_records
            if isinstance(p, dict) and p.get("bike", p.get("frame")) == frame
        ]
        for idx, previous in enumerate(matching_previous):
            baseline = float(previous.get("verified_m", previous.get("baseline_m", 0)))
            suffix = "" if len(matching_previous) == 1 else f"-{idx + 1}"
            cycles.append({
                "cycle_id": f"policy-previous-{frame}{suffix}",
                "frame": frame,
                "starts_at": previous.get("reset_at", previous.get("at")),
                "baseline_verified_m": _r(baseline),
                "limit_m": limit,
                "ended_at": None,
                "closed_by_seq": None,
                "segment_seqs": [],
                "verified_added_m": None,
                "proven_lower_total_m": None,
                "possible_upper_total_m": None,
                "threshold_status": None,
                "decision": None,
            })

        # ready-after-service review 开启新周期。
        for review in self._related(frame, "review"):
            if review.get("finding") != "ready-after-service":
                continue
            start = review.get("at")
            service_baseline = review.get("verified_m", review.get("service_m", 0))
            if not isinstance(service_baseline, (int, float)):
                service_baseline = 0
            cycles.append({
                "cycle_id": f"review-{review.get('seq')}",
                "frame": frame,
                "starts_at": start,
                "baseline_verified_m": _r(service_baseline),
                "limit_m": limit,
                "ended_at": None,
                "closed_by_seq": review.get("seq"),
                "release_install": review.get("install"),
                "segment_seqs": [],
                "verified_added_m": None,
                "proven_lower_total_m": None,
                "possible_upper_total_m": None,
                "threshold_status": None,
                "decision": None,
            })

        if not cycles:
            mount_times = [i.get("mounted_at") for i in self.installs.values()
                           if i.get("frame") == frame and isinstance(i.get("mounted_at"), (int, float))]
            cycles.append({
                "cycle_id": f"onboard-{frame}",
                "frame": frame,
                "starts_at": min(mount_times) if mount_times else self.as_of,
                "baseline_verified_m": 0,
                "limit_m": limit,
                "ended_at": None,
                "closed_by_seq": None,
                "segment_seqs": [],
            })

        cycles.sort(key=lambda c: (c.get("starts_at") is None, c.get("starts_at") or 0))
        # 前一周期在新服务时刻结束。
        for idx, cycle in enumerate(cycles):
            if idx + 1 < len(cycles):
                cycle["ended_at"] = cycles[idx + 1].get("starts_at")
                cycle["closed_by_seq"] = cycles[idx + 1].get("closed_by_seq")

        segments = self.accounts(frame)
        for cycle in cycles:
            start = cycle.get("starts_at")
            end = cycle.get("ended_at")
            chosen = []
            for p in segments:
                interval = p.get("interval")
                t = interval[0] if interval else None
                if start is not None and t is not None and float(t) < float(start):
                    continue
                if end is not None and t is not None and float(t) >= float(end):
                    continue
                if t is not None and float(t) >= float(self.as_of):
                    continue
                chosen.append(p)
            cycle["segment_seqs"] = [p["seq"] for p in chosen]
            verified = _sum_range([
                (p["effective_m"]["min"], p["effective_m"]["max"])
                for p in chosen if p.get("effective_m")
            ])
            lower_added = sum(float(p["proven_lower_m"]) for p in chosen
                              if p.get("proven_lower_m") is not None)
            upper_values = [p.get("possible_upper_m") for p in chosen]
            has_overlap = any(p.get("overlapping_account_seqs") for p in chosen)
            if not chosen:
                upper_added = None
            else:
                upper_added = sum(float(v) for v in upper_values) if all(v is not None for v in upper_values) else None
                if has_overlap:
                    upper_added = None
            has_lower = any(p.get("proven_lower_m") is not None for p in chosen)
            baseline = float(cycle.get("baseline_verified_m") or 0)
            cycle["verified_added_m"] = {"min": _r(verified[0]), "max": _r(verified[1])} if verified else None
            cycle["proven_lower_total_m"] = _r(baseline + lower_added) if has_lower else _r(baseline)
            cycle["possible_upper_total_m"] = _r(baseline + upper_added) if upper_added is not None else None
            cycle["threshold_assessment"] = self.assess_threshold(
                baseline, chosen, limit, absolute=True
            )
            if start is not None and float(self.as_of) <= float(start):
                cycle["threshold_assessment"].update({
                    "status": "cycle_not_started",
                    "decision": "release_with_baseline",
                    "possible_upper_total_m": _r(baseline),
                    "dispatch_action": "按已核定基线和维修复检放行",
                    "trip_action": "班次结束后再核对里程",
                    "instruction": "新周期尚未到生效时间；此时无记录不代表事后证实未移动",
                })
                cycle["possible_upper_total_m"] = _r(baseline)
            cycle["threshold_status"] = cycle["threshold_assessment"]["status"]
            cycle["decision"] = cycle["threshold_assessment"]["decision"]
            if cycle.get("closed_by_seq") is not None:
                cycle["final_disposition"] = "closed_by_completed_service_review"
        return cycles

    def assess_threshold(
        self, baseline: float, segments: list[dict[str, Any]], limit: Number | None,
        absolute: bool = True,
    ) -> dict[str, Any]:
        if limit is None:
            return {"status": "no_policy_threshold", "decision": "configure_limit"}
        threshold = float(limit)
        lower_added = sum(float(p["proven_lower_m"]) for p in segments
                          if p.get("proven_lower_m") is not None)
        lower_total = baseline + lower_added
        uppers = [p.get("possible_upper_m") for p in segments]
        has_overlap = any(p.get("overlapping_account_seqs") for p in segments)
        if not segments:
            upper_added = None
        else:
            upper_added = (sum(float(v) for v in uppers)
                           if all(v is not None for v in uppers) and not has_overlap else None)
        upper_total = baseline + upper_added if upper_added is not None else None

        pending = [{
            "seq": p.get("seq"),
            "shift_refs": p.get("shift_refs"),
            "status": p.get("status"),
            "proven_lower_m": p.get("proven_lower_m"),
            "possible_upper_m": p.get("possible_upper_m"),
            "missing_evidence": p.get("missing_evidence"),
        } for p in segments if p.get("status") in {STATUS_UNCONFIRMED, STATUS_CONFLICTED}]

        boundary_seqs: list[Any] = []
        if not has_overlap:
            cumulative = baseline
            for p in sorted(segments, key=lambda x: ((x.get("interval") or [0])[0], x.get("seq") or 0)):
                before = cumulative
                if p.get("possible_upper_m") is None:
                    break
                cumulative += float(p["possible_upper_m"])
                if before + 1e-9 < threshold <= cumulative + 1e-9:
                    boundary_seqs.append(p.get("seq"))
                    break

        if lower_total + 1e-9 >= threshold:
            status, decision = "definitely_over", "hold_for_service"
        elif upper_total is None:
            status, decision = "upper_unknown", "hold_or_supplement_evidence"
        elif upper_total + 1e-9 < threshold:
            status, decision = "within_all_possible_bounds", "mileage_clear"
        else:
            status, decision = "boundary_uncertain", "defer_dispatch_and_supplement_listed_trips"

        gap_to_prove_clear = None
        gap_to_prove_due = None
        if upper_total is not None:
            gap_to_prove_clear = _r(max(0.0, threshold - upper_total))
        gap_to_prove_due = _r(max(0.0, threshold - lower_total))
        actions = {
            "definitely_over": ("暂缓出勤并立即安排保养", "按保养单处理，不以补证据替代保养"),
            "boundary_uncertain": ("暂缓放行或要求补证后复核", "圈定 pending_segments/shift_refs 对应行程补证据"),
            "upper_unknown": ("暂缓出勤", "为无上界区间补齐定位/复检证据"),
            "within_all_possible_bounds": ("里程口径可继续", "仍需确认班次里程并结清维修单"),
            "no_policy_threshold": ("配置阈值", "补充 policy.maintenance.limit_m"),
        }.get(status, ("人工复核", "补充证据"))
        return {
            "threshold_m": _r(threshold),
            "baseline_m": _r(baseline),
            "proven_lower_total_m": _r(lower_total),
            "possible_upper_total_m": _r(upper_total) if upper_total is not None else None,
            "status": status,
            "decision": decision,
            "dispatch_action": actions[0],
            "trip_action": actions[1],
            "boundary_segment_seqs": boundary_seqs,
            "pending_segments": pending,
            "additional_proven_m_needed_to_prove_due": gap_to_prove_due,
            "margin_below_possible_upper_to_clear": gap_to_prove_clear,
            "instruction": (
                "下界已过阈值：必须回站保养" if status == "definitely_over" else
                "所有可能上界仍低于阈值：里程口径可放行" if status == "within_all_possible_bounds" else
                "无法证明未跨阈值：暂缓出勤，并优先补齐列出的班次/区间证据" if status == "boundary_uncertain" else
                "存在无上界证据：不能因算不出里程而标记可继续出勤"
            ),
        }

    # ---------- 车体总报告 ----------

    def bike_report(self, frame: Any) -> dict[str, Any]:
        segments = self.pulse_segments(frame)
        bike_shifts = self.shifts(frame)
        orders = self.service_orders(frame)
        cycles = self.maintenance_cycles(frame)
        current_cycle = cycles[-1] if cycles else None

        open_orders = [o for o in orders if not str(o["status"]).startswith("closed")]
        pending_shift_reports = [s for s in bike_shifts if s.get("reconciliation_due")]
        pending_shifts = [s["ref"] for s in pending_shift_reports]
        active_shifts = [s["ref"] for s in bike_shifts if s.get("schedule") in {"upcoming", "in_progress"}]
        threshold = (current_cycle or {}).get("threshold_assessment")
        current_start = (current_cycle or {}).get("starts_at")

        holds: list[dict[str, Any]] = []
        for order in open_orders:
            holds.append({"severity": "service", "blocking": True, "code": order["status"], "id": order["id"],
                          "message": "维修/打滑复检未按匹配的车体、设备和时间范围消除"})
        if threshold and threshold["status"] in {"definitely_over", "boundary_uncertain", "upper_unknown"}:
            holds.append({"severity": "maintenance", "blocking": True, "code": threshold["status"],
                          "message": threshold["instruction"],
                          "pending_segments": threshold.get("pending_segments", [])})
        for shift in pending_shift_reports:
            interval = shift.get("interval")
            historical = (
                current_start is not None and interval is not None
                and float(interval[1]) <= float(current_start)
            )
            holds.append({
                "severity": "evidence",
                "blocking": not historical,
                "scope": "historical_shift_correction" if historical else "current_shift_reconciliation",
                "code": "shift_mileage_unconfirmed",
                "shift": shift.get("ref"),
                "message": ("旧班次更正未结清，但已被后续 service cycle 接续；仍需更正骑手里程"
                            if historical else
                            "班次里程缺少可确证的车体移动证据，不能标为已结清"),
            })

        dispatch_allowed = not any(h.get("blocking", True) for h in holds)

        mileage_cleared = not pending_shifts and (threshold or {}).get("status") == "within_all_possible_bounds"
        blocking_holds = [h for h in holds if h.get("blocking", True)]
        if blocking_holds:
            release_status = "hold_for_evidence_or_service"
        elif mileage_cleared:
            release_status = "ready"
        elif any(h["severity"] == "evidence" for h in holds):
            release_status = "released_with_historical_correction"
        elif active_shifts or (threshold or {}).get("status") == "cycle_not_started":
            release_status = "released_pending_shift_reconciliation"
        else:
            release_status = "ready_with_limited_evidence"

        priority = 0
        if threshold:
            priority += {"definitely_over": 100, "upper_unknown": 80, "boundary_uncertain": 70}.get(
                threshold["status"], 0)
        priority += 50 * len([o for o in open_orders if o.get("issue") == "slip_check"])
        priority += 20 * len(pending_shifts)

        return {
            "frame": frame,
            "installs": [i for i in self.installs.values() if i.get("frame") == frame],
            "counter_chains": [c for c in self.counter_chains(frame)],
            "pulse_segments": segments,
            "shifts": bike_shifts,
            "upcoming_or_active_shifts": active_shifts,
            "service_orders": orders,
            "maintenance_cycles": cycles,
            "current_maintenance": current_cycle,
            "release": {
                "dispatch_allowed": dispatch_allowed,
                "mileage_cleared": mileage_cleared,
                "mechanical_release_seq": self._latest_release_seq(frame),
                "status": release_status,
                "holds": holds,
            },
            "inspection_priority": priority,
            "errors": [e for e in self.errors if e.get("seq") in {s.get("seq") for s in segments}],
        }

    def _latest_release_seq(self, frame: Any) -> int | None:
        seq = None
        for row in self._related(frame, "review"):
            if row.get("finding") == "ready-after-service":
                seq = row.get("seq")
        return seq

    def report(self, bike: Any | None = None) -> dict[str, Any]:
        frames = [bike] if bike is not None else self.frames
        # policy previous bike may not have observations? include it.
        previous_bike = (self.policy.get("previous", {}) or {}).get("bike")
        if bike is None and previous_bike and previous_bike not in frames:
            frames.append(previous_bike)
        bikes = [self.bike_report(f) for f in frames if f is not None]
        queue = sorted(
            ({"frame": b["frame"], "priority": b["inspection_priority"],
              "release_status": b["release"]["status"],
              "holds": b["release"]["holds"]} for b in bikes),
            key=lambda x: x["priority"], reverse=True,
        )
        return {
            "as_of": _r(self.as_of),
            "bikes": bikes,
            "inspection_queue": queue,
            "errors": self.errors,
            "counts": {
                "observations": len(self.rows),
                "bikes": len(bikes),
                "installs": len(self.installs),
                "errors": len(self.errors),
            },
        }


def build_report(
    observations: list[dict[str, Any]],
    policy: dict[str, Any] | None = None,
    devices: dict[str, Any] | None = None,
    bike: str | None = None,
    as_of: Number | None = None,
) -> dict[str, Any]:
    return FleetLedger(observations, policy, devices, as_of=as_of).report(bike)
