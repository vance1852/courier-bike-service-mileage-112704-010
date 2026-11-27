"""本地事件接入、幂等存储与新车/轮组/班组放行初始化。"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from fleetledger import build_report


class EventStore:
    """内存事件表 + 可选 NDJSON 追加持久化。

    seq 是回放/接收顺序，不等同事件发生时间。设备补送的旧物理区间可以携带旧的
    from/until/arrived；服务端仍按接收顺序分配新的 seq。
    """

    def __init__(self, seed: list[dict[str, Any]] | None = None, path: str | Path | None = None):
        self.path = Path(path) if path else None
        self._lock = threading.RLock()
        self.events: list[dict[str, Any]] = []
        self._client_ids: dict[str, int | str] = {}
        # 基础回放记录在前，运行期追加的 state 在后，保证 /observations 游标顺序。
        for row in seed or []:
            self._ingest(dict(row), persist=False, assign_seq=False)
        if self.path and self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self._ingest(json.loads(line), persist=False, assign_seq=False)

    def _next_seq(self) -> int:
        ints = [e.get("seq") for e in self.events if isinstance(e.get("seq"), int)]
        return (max(ints) + 1) if ints else 1

    def _ingest(self, event: dict[str, Any], persist: bool, assign_seq: bool = True) -> tuple[dict[str, Any], bool]:
        client_id = event.get("id") or event.get("event_id")
        if client_id is not None and client_id in self._client_ids:
            seq = self._client_ids[client_id]
            existing = next((e for e in self.events if e.get("seq") == seq or e.get("id") == client_id), None)
            if existing is None:
                raise RuntimeError("幂等索引指向不存在事件")
            return existing, False

        row = dict(event)
        if not isinstance(row.get("seq"), int):
            row["seq"] = self._next_seq()
        elif any(e.get("seq") == row["seq"] for e in self.events):
            raise ValueError(f"seq {row['seq']} 已存在；补送事件应使用新的接收 seq 和物理 from/until")

        # 保持按 seq 的回放页连续；引擎内部会再排序。
        self.events.append(row)
        if client_id is not None:
            self._client_ids[client_id] = row["seq"]

        if persist and self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        return row, True

    def add(self, event: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        if not isinstance(event, dict):
            raise ValueError("事件必须是 JSON 对象")
        for key in ("id", "event_id", "device", "kind", "frame", "install", "ref", "boot"):
            value = event.get(key)
            if value is not None and not isinstance(value, (str, int, float, bool)):
                raise ValueError(f"事件字段 {key} 必须是标量")
        with self._lock:
            return self._ingest(event, persist=True, assign_seq=True)

    def add_many(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        with self._lock:
            for event in events:
                row, created = self.add(event)
                out.append({"event": row, "created": created})
        return out

    def page(self, after: int = 0, limit: int = 16) -> dict[str, Any]:
        with self._lock:
            page = self.events[after:after + limit]
            return {"items": page, "cursor": page[-1]["seq"] if page else after}

    def all(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(e) for e in self.events]

    def report(self, policy: dict[str, Any], devices: dict[str, Any], bike: str | None = None,
               as_of: float | int | None = None):
        with self._lock:
            return build_report(self.all(), policy, devices, bike, as_of=as_of)


def onboard_events(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """把新车/轮组/班组资料转换成可重放的 mount/shift 事件。

    spec 示例::

        {"fleet": [{
          "frame": "N1",
          "wheels": [{"install": "W1", "sensor": "rear", "size": "large_m", "at": 0}],
          "shifts": [{"ref": "T-1", "from": 10, "until": 60, "crew": "甲班"}]
        }]}
    """
    if not isinstance(spec, dict) or not isinstance(spec.get("fleet"), list):
        raise ValueError("onboarding 必须包含 fleet 数组")
    events: list[dict[str, Any]] = list(spec.get("observations", []))
    for bike in spec["fleet"]:
        frame = bike.get("frame") or bike.get("bike")
        if not frame:
            raise ValueError("fleet 项缺少 frame/bike")
        for wheel in bike.get("wheels", []):
            install = wheel.get("install")
            if not install:
                raise ValueError("wheel 缺少 install")
            events.append({
                "device": "bike",
                "kind": "mount",
                "at": wheel.get("at", bike.get("at", 0)),
                "frame": frame,
                "sensor": wheel.get("sensor", "rear"),
                "size": wheel.get("size"),
                "circumference_m": wheel.get("circumference_m"),
                "install": install,
                "id": wheel.get("event_id") or f"onboard-mount-{install}",
            })
        for shift in bike.get("shifts", []):
            ref = shift.get("ref")
            if not ref or "from" not in shift or "until" not in shift:
                raise ValueError("shift 缺少 ref/from/until")
            events.append({
                "device": "desk",
                "kind": "shift",
                "from": shift["from"],
                "until": shift["until"],
                "frame": frame,
                "ref": ref,
                "rider": shift.get("rider"),
                "crew": shift.get("crew") or shift.get("team"),
                "id": shift.get("event_id") or f"onboard-shift-{ref}",
            })
    return events


def initial_release(spec: dict[str, Any], policy: dict[str, Any], devices: dict[str, Any]) -> dict[str, Any]:
    """为一批新车/轮组/班组生成初始放行核对。"""
    events = onboard_events(spec)
    report = build_report(events, spec.get("policy", policy), spec.get("devices", devices),
                          as_of=spec.get("as_of"))
    frame_ids = {b.get("frame") or b.get("bike") for b in spec.get("fleet", [])}
    bikes = [b for b in report["bikes"] if b.get("frame") in frame_ids]
    queue_frames = {b["frame"] for b in bikes}
    return {
        "registered_events": events,
        "inspection_queue": [q for q in report["inspection_queue"] if q.get("frame") in queue_frames],
        "bikes": bikes,
        "counts": {**report["counts"], "bikes": len(bikes)},
    }
