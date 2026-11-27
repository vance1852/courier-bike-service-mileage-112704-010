"""本地设备资料回放、事件接入与里程/保养报告入口。"""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fleetledger import FleetLedger, build_report
from ingest import EventStore, initial_release, onboard_events

# 便于不同调用习惯引用同一内核。
build_ledger = build_report
evaluate_fleet = build_report

ROOT = Path(__file__).resolve().parent


def read(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def observations(path=None):
    path = path or ROOT / "observations.ndjson"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if [r["seq"] for r in rows] != list(range(1, len(rows) + 1)):
        raise ValueError("观测序号须连续")
    return rows


def format_report(report: dict) -> str:
    lines = ["轮速里程与保养接续核对", "=" * 28]
    for bike in report["bikes"]:
        release = bike["release"]
        lines.append(f"\n车体 {bike['frame']}｜放行状态：{release['status']}｜回站优先级：{bike['inspection_priority']}")
        current = bike.get("current_maintenance") or {}
        assessment = current.get("threshold_assessment") or {}
        if assessment:
            upper = assessment.get("possible_upper_total_m")
            upper_text = f"{upper}m" if upper is not None else "无上界"
            lines.append(
                "  保养阈值："
                f"下界 {assessment.get('proven_lower_total_m')}m / "
                f"可能上界 {upper_text} / "
                f"阈值 {assessment.get('threshold_m')}m；{assessment.get('instruction')}"
            )
        for shift in bike["shifts"]:
            verified = shift.get("verified_m")
            verified_text = f"{verified['min']}–{verified['max']}m" if verified else "无可核定区间"
            upper = shift.get("possible_upper_m")
            upper_text = f"{upper}m" if upper is not None else "无上界/资料不足"
            lines.append(
                f"  班次 {shift['ref']}：{shift['status']}；有效 {verified_text}；"
                f"轮速换算 {shift.get('wheel_recorded_m')}m；"
                f"可能上界 {upper_text}"
            )
            correction = shift.get("correction")
            if correction:
                current = correction.get("current_verified_m") or {}
                current_text = f"{current.get('min')}–{current.get('max')}m" if current else "资料不足"
                original = correction.get("original_confirmed_m")
                original_text = f"{original[0]}–{original[1]}m" if original else "无原声明"
                lines.append(
                    f"    原 statement seq={correction['original_statement_seq']} "
                    f"确认 {original_text}，引用核对="
                    f"{correction['faithful_to_original_refs']}；现核定 "
                    f"{current_text}，待补段 {correction['pending_segment_seqs']}"
                )
        for order in bike["service_orders"]:
            scope = order.get("restored_scope") or {}
            lines.append(
                f"  维修/打滑单 {order['id']}：{order['status']}"
                + (f"；复检 seq={order['matching_review_seq']}，恢复范围 "
                   f"{scope.get('frame')}/{scope.get('install')}/{scope.get('covered')}"
                   if order.get("matching_review_seq") else "")
            )
        for hold in release["holds"]:
            target = hold.get("shift") or hold.get("id") or hold.get("code")
            lines.append(f"  搁置原因[{hold['severity']}] {target}：{hold['message']}")
    if report.get("errors"):
        lines.append("\n资料错误：")
        for error in report["errors"]:
            lines.append(f"  seq={error.get('seq')} {error.get('code')}: {error.get('message')}")
    return "\n".join(lines)


def listen(rows, port, policy=None, devices=None, store=None, state_path=None):
    if policy is None:
        policy = read("policy.json")
    if devices is None:
        devices = read("devices.json")
    if store is None:
        store = EventStore(rows, state_path)

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, body):
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def query(self):
            return parse_qs(urlsplit(self.path).query)

        def first(self, qs, key, default=None):
            values = qs.get(key)
            return values[0] if values else default

        def read_json_body(self, max_size=1_000_000):
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= max_size:
                    raise ValueError("body size")
                return json.loads(self.rfile.read(size))
            except (ValueError, json.JSONDecodeError) as exc:
                self.reply(400, {"error": "请求体必须是不超过限制的 JSON", "detail": str(exc)})
                return None

        def do_GET(self):
            path = urlsplit(self.path).path
            qs = self.query()
            if path == "/":
                self.reply(200, {
                    "service": "fleet-wheel-ledger",
                    "endpoints": [
                        "GET /devices", "GET /policy", "GET /observations",
                        "GET /report?bike=F4", "GET /bikes",
                        "GET /shifts?ref=J-1", "GET /rider?shift=J-1",
                        "GET /statements?seq=10", "GET /corrections?shift=J-1",
                        "GET /orders?bike=F4", "GET /maintenance",
                        "POST /events", "POST /readings", "POST /pulse", "POST /stand-switch",
                        "POST /reviews", "POST /service-orders", "POST /corrections",
                        "POST /release", "POST /onboarding",
                        "POST /intents",
                    ],
                })
                return
            if path == "/devices":
                self.reply(200, devices)
                return
            if path == "/policy":
                self.reply(200, policy)
                return
            if path == "/observations":
                try:
                    after = int(self.first(qs, "after", "0"))
                    limit = int(self.first(qs, "limit", "16"))
                    if after < 0 or not 1 <= limit <= 100:
                        raise ValueError
                except (ValueError, TypeError):
                    self.reply(400, {"error": "无效游标"})
                    return
                self.reply(200, store.page(after, limit))
                return

            bike = self.first(qs, "bike")
            known_by_seq = self.first(qs, "known_by_seq")
            as_of_text = self.first(qs, "as_of")
            as_of = None
            if as_of_text is not None:
                try:
                    as_of = float(as_of_text)
                    if as_of < 0:
                        raise ValueError
                    as_of = int(as_of) if as_of.is_integer() else as_of
                except ValueError:
                    self.reply(400, {"error": "as_of 必须是非负逻辑时间"})
                    return
            if known_by_seq is not None:
                try:
                    cutoff = int(known_by_seq)
                    if cutoff < 0:
                        raise ValueError
                except ValueError:
                    self.reply(400, {"error": "known_by_seq 必须是非负整数"})
                    return
                report = build_report(
                    [e for e in store.all() if not isinstance(e.get("seq"), int) or e["seq"] <= cutoff],
                    policy, devices, bike, as_of=as_of,
                )
            else:
                report = store.report(policy, devices, bike, as_of=as_of)

            if path == "/report":
                self.reply(200, report)
                return
            if path == "/bikes":
                self.reply(200, {
                    "inspection_queue": report["inspection_queue"],
                    "bikes": [{
                        "frame": b["frame"],
                        "release": b["release"],
                        "inspection_priority": b["inspection_priority"],
                        "current_maintenance": b.get("current_maintenance"),
                    } for b in report["bikes"]],
                })
                return
            if path == "/shifts":
                ref = self.first(qs, "ref")
                shifts = [s for b in report["bikes"] for s in b["shifts"]
                          if not ref or s.get("ref") == ref]
                if ref and not shifts:
                    self.reply(404, {"error": "未找到班次", "ref": ref})
                else:
                    self.reply(200, {"shifts": shifts})
                return
            if path == "/orders" or path == "/maintenance":
                if path == "/maintenance":
                    cycles = [c for b in report["bikes"] for c in b["maintenance_cycles"]]
                    self.reply(200, {"cycles": cycles, "inspection_queue": report["inspection_queue"]})
                    return
                orders = [o for b in report["bikes"] for o in b["service_orders"]]
                if bike:
                    orders = [o for o in orders if o.get("frame") == bike]
                self.reply(200, {"orders": orders})
                return
            if path == "/statements":
                seq = self.first(qs, "seq")
                statements = [s for b in report["bikes"] for sh in b["shifts"] for s in sh["statements"]]
                if seq is not None:
                    statements = [s for s in statements if str(s.get("seq")) == seq]
                    if not statements:
                        self.reply(404, {"error": "未找到 statement", "seq": seq})
                        return
                self.reply(200, {"statements": statements})
                return
            if path == "/corrections":
                ref = self.first(qs, "shift") or self.first(qs, "ref")
                corrections = [sh.get("correction") for b in report["bikes"] for sh in b["shifts"]
                               if sh.get("correction") and (not ref or sh.get("ref") == ref)]
                stored = [e for e in store.all() if e.get("kind") == "statement_correction"
                          and (not ref or e.get("shift") == ref)]
                self.reply(200, {"corrections": corrections, "issued_records": stored})
                return
            if path == "/rider":
                ref = self.first(qs, "shift") or self.first(qs, "ref")
                if not ref:
                    self.reply(400, {"error": "请用 ?shift=J-1 指定骑手班次"})
                    return
                shift = next((s for b in report["bikes"] for s in b["shifts"] if s.get("ref") == ref), None)
                if not shift:
                    self.reply(404, {"error": "未找到班次", "shift": ref})
                    return
                self.reply(200, {"shift": ref, "rider": shift.get("rider"), "crew": shift.get("crew"),
                                 "mileage": {
                                     "status": shift["status"],
                                     "verified_m": shift.get("verified_m"),
                                     "possible_upper_m": shift.get("possible_upper_m"),
                                     "wheel_recorded_m": shift.get("wheel_recorded_m"),
                                     "stationary_proven": shift.get("stationary_proven"),
                                 },
                                 "correction": shift.get("correction"),
                                 "pending_segments": shift.get("pending_segments")})
                return
            if path == "/releases":
                releases = [r for r in store.all() if r.get("kind") in {"release_granted", "release_recorded"}]
                if bike:
                    releases = [r for r in releases if r.get("frame") == bike]
                self.reply(200, {"releases": releases})
                return
            self.reply(404, {"error": "路径不存在"})

        def do_POST(self):
            path = urlsplit(self.path).path
            if path == "/intents":
                try:
                    size = int(self.headers["Content-Length"])
                    if not 0 < size <= 65536:
                        raise ValueError
                    data = json.loads(self.rfile.read(size))
                    if data["device"] not in devices or not all(
                        isinstance(data[k], str) and data[k] for k in ("id", "action")
                    ):
                        raise ValueError
                except (KeyError, ValueError, TypeError):
                    self.reply(400, {"error": "消息缺少有效设备或动作标识"})
                    return
                self.reply(202, {"id": data["id"], "device": data["device"], "effect": "received-only"})
                return

            data = self.read_json_body()
            if data is None:
                return

            try:
                if path in {"/corrections", "/correct-statement"}:
                    if not isinstance(data, dict) or not data.get("shift"):
                        self.reply(400, {"error": "更正必须包含 shift"})
                        return
                    ref = data["shift"]
                    ledger_report = store.report(policy, devices)
                    shift = next((s for b in ledger_report.get("bikes", [])
                                  for s in b["shifts"] if s.get("ref") == ref), None)
                    if shift is None:
                        self.reply(404, {"error": "未找到班次", "shift": ref})
                        return
                    correction = shift.get("correction")
                    if correction is None:
                        self.reply(409, {"error": "当前重算结果与原凭据一致或缺少原 statement",
                                        "shift": ref})
                        return
                    event = {
                        "device": "desk",
                        "kind": "statement_correction",
                        "at": data.get("at", ledger_report.get("as_of")),
                        "frame": shift.get("frame"),
                        "shift": ref,
                        "correction": correction,
                        "issued_by": data.get("issued_by") or data.get("by"),
                    }
                    if data.get("id"):
                        event["id"] = data["id"]
                    row, created = store.add(event)
                    self.reply(201 if created else 200, {"correction": correction, "record": row,
                                                        "created": created})
                    return

                release_path = path in {"/release", "/releases"} or (
                    path.startswith("/bikes/") and path.endswith("/release")
                )
                if release_path:
                    if not isinstance(data, dict):
                        self.reply(400, {"error": "放行记录必须是 JSON 对象"})
                        return
                    frame = data.get("frame")
                    if not frame and path.startswith("/bikes/"):
                        frame = path.split("/")[2]
                    if not frame:
                        self.reply(400, {"error": "放行必须包含 frame"})
                        return
                    if not isinstance(frame, (str, int)) or isinstance(frame, bool):
                        self.reply(400, {"error": "frame 必须是字符串或整数"})
                        return
                    as_of = data.get("as_of")
                    assessment = store.report(policy, devices, frame, as_of=as_of)
                    bike_report = next((b for b in assessment["bikes"] if b.get("frame") == frame), None)
                    if bike_report is None:
                        self.reply(404, {"error": "未找到车体", "frame": frame})
                        return
                    release = bike_report["release"]
                    if not release["dispatch_allowed"]:
                        self.reply(409, {
                            "error": "存在未消除的保养/维修或已结束班次证据搁置，不能放行",
                            "frame": frame,
                            "release": release,
                        })
                        return
                    event = {
                        "device": "desk",
                        "kind": "release_granted",
                        "at": data.get("at", assessment.get("as_of")),
                        "frame": frame,
                        "granted_by": data.get("granted_by") or data.get("by"),
                        "crew": data.get("crew"),
                        "release_status": release["status"],
                        "mechanical_release_seq": release.get("mechanical_release_seq"),
                        "current_cycle_id": (bike_report.get("current_maintenance") or {}).get("cycle_id"),
                    }
                    if data.get("id"):
                        event["id"] = data["id"]
                    row, created = store.add(event)
                    self.reply(201 if created else 200, {"release": release, "record": row,
                                                        "created": created})
                    return

                aliases = {
                    "/pulse": ("pulse", "front"),
                    "/wheel-speed": ("pulse", "front"),
                    "/stand": ("support", "stand"),
                    "/stand-switch": ("support", "stand"),
                    "/support": ("support", "stand"),
                    "/reviews": ("review", "desk"),
                    "/review": ("review", "desk"),
                }
                if path in aliases:
                    if not isinstance(data, dict):
                        self.reply(400, {"error": "该端点接收单个 JSON 对象"})
                        return
                    kind, default_device = aliases[path]
                    data["kind"] = kind
                    data.setdefault("device", default_device)
                    row, created = store.add(data)
                    self.reply(201 if created else 200, {"event": row, "created": created})
                    return

                if path in {"/events", "/observations", "/readings"}:
                    if isinstance(data, list):
                        events = data
                    elif isinstance(data, dict) and isinstance(data.get("events"), list):
                        events = data["events"]
                    else:
                        events = [data]
                    results = store.add_many(events)
                    status = 200 if results and all(not r["created"] for r in results) else 202
                    self.reply(status, {"received": len(results), "results": results})
                    return

                if path == "/service-orders":
                    if not isinstance(data, dict) or not data.get("frame") or not data.get("id"):
                        self.reply(400, {"error": "维修单必须包含 id 和 frame"})
                        return
                    event = {
                        "device": "desk",
                        "kind": data.pop("kind", "work_order"),
                        **data,
                    }
                    row, created = store.add(event)
                    self.reply(201 if created else 200, {"order": row, "created": created})
                    return

                if path == "/onboarding":
                    events = onboard_events(data)
                    results = store.add_many(events)
                    report = store.report(policy, devices)
                    self.reply(202, {
                        "registered": results,
                        "inspection_queue": report["inspection_queue"],
                        "counts": report["counts"],
                    })
                    return
            except (ValueError, TypeError, KeyError, RuntimeError) as exc:
                self.reply(400, {"error": str(exc)})
                return

            self.reply(404, {"error": "路径不存在"})

        def log_message(self, format, *args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main(argv=None):
    cli = argparse.ArgumentParser(description="本地设备资料回放与里程/保养核对")
    cli.add_argument("--listen", type=int, help="回环地址的本机端口")
    cli.add_argument("--scene", type=Path, help="同格式的观测记录")
    cli.add_argument("--report", action="store_true", help="输出里程、班次和保养核对")
    cli.add_argument("--json", action="store_true", help="与 --report/--onboard 一起输出 JSON")
    cli.add_argument("--bike", help="只报告指定车体")
    cli.add_argument("--as-of", type=float, help="按逻辑时间判断班次是否已结束/周期是否已开始")
    cli.add_argument("--state", type=Path, help="POST 事件的 NDJSON 追加持久化文件")
    cli.add_argument("--onboard", type=Path, help="新车/轮组/班组 JSON 初始化资料")
    args = cli.parse_args(argv)

    policy = read("policy.json")
    devices = read("devices.json")

    if args.onboard:
        spec = json.loads(args.onboard.read_text(encoding="utf-8"))
        if args.as_of is not None:
            spec["as_of"] = args.as_of
        result = initial_release(spec, policy, devices)
        persisted = 0
        if args.state:
            store = EventStore([], args.state)
            results = store.add_many(onboard_events(spec))
            persisted = sum(1 for item in results if item.get("created"))
        if args.json:
            result["persisted_events"] = persisted
            result["state_path"] = str(args.state) if args.state else None
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(format_report({"bikes": result["bikes"], "inspection_queue": result["inspection_queue"],
                                 "errors": [], "counts": result["counts"]}))
            if args.state:
                print(f"\n已幂等写入 {persisted} 条新 mount/shift 资料到 {args.state}")
            else:
                print("\n已生成 mount/shift 资料（预览）；加 --state 可幂等写入本地事件日志")
        return

    events = observations(args.scene)

    if args.report:
        as_of = int(args.as_of) if args.as_of is not None and float(args.as_of).is_integer() else args.as_of
        report = build_report(events, policy, devices, args.bike, as_of=as_of)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(format_report(report))
        return

    if args.listen is None:
        print(f"读取 {len(devices)} 个设备或来源，{len(events)} 条观测")
        print("使用 --report 查看里程依据与保养接续，或 --listen 8765 启动本地接入端")
    else:
        with listen(events, args.listen, policy, devices, state_path=args.state) as server:
            print(f"监听 127.0.0.1:{server.server_port}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
