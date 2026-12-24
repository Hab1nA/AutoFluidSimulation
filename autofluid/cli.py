"""Command line interface: `autofluid serve|agent|status|...`."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

import httpx


class CliError(RuntimeError):
    """User-facing CLI error."""


def _api_client(args: argparse.Namespace) -> "ApiClient":
    url = args.url or os.environ.get("AUTOFLUID_API_URL", "").strip() or "http://127.0.0.1:8787"
    token = (
        args.token
        if getattr(args, "token", None) is not None
        else os.environ.get("AUTOFLUID_API_TOKEN", "").strip()
    )
    return ApiClient(url, token or "")


class ApiClient:
    """Thin synchronous HTTP client for the daemon API."""

    def __init__(self, base_url: str, token: str) -> None:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=httpx.Timeout(120.0, connect=10.0),
        )

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._client.request(method, path, **kwargs)
        if response.status_code >= 400:
            try:
                payload = response.json()
                detail = payload.get("detail", payload) if isinstance(payload, dict) else payload
            except Exception:
                detail = response.text
            raise CliError(f"HTTP {response.status_code}: {detail}")
        content_type = response.headers.get("content-type", "")
        if content_type.startswith("application/json"):
            return response.json()
        return response.text

    def get(self, path: str, **kwargs: Any) -> Any:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> Any:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> Any:
        return self.request("PUT", path, **kwargs)

    def close(self) -> None:
        self._client.close()


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def _cmd_serve(args: argparse.Namespace) -> int:
    from autofluid.api.server import run_server

    run_server(args.config, listen=args.listen)
    return 0


def _cmd_agent(args: argparse.Namespace) -> int:
    from autofluid.agent.agent import load_agent_bootstrap, run_agent

    bootstrap = load_agent_bootstrap(args.config)
    run_agent(
        bootstrap,
        agent_id=args.agent_id,
        daemon_url=args.daemon_url,
        token=args.token,
    )
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    client = _api_client(args)
    try:
        state = client.get("/api/v1/state")
    finally:
        client.close()
    if args.json:
        _print_json(state)
        return 0
    print(f"engine_status: {state.get('engine_status')}")
    run = state.get("run")
    if run:
        print(
            f"run: {run.get('run_id')} {run.get('status')} "
            f"configs={run.get('config_count')}"
        )
        for stage, counts in sorted((run.get("counts") or {}).items()):
            summary = ", ".join(f"{key}={value}" for key, value in sorted(counts.items()))
            print(f"  {stage}: {summary}")
    workers = state.get("workers") or {}
    print(f"workers: online={workers.get('online')} total={workers.get('total')}")
    return 0


def _cmd_start(args: argparse.Namespace) -> int:
    client = _api_client(args)
    try:
        state = client.post("/api/v1/pipeline/start")
    finally:
        client.close()
    _print_json(state)
    return 0


def _cmd_pause(args: argparse.Namespace) -> int:
    client = _api_client(args)
    try:
        state = client.post("/api/v1/pipeline/pause")
    finally:
        client.close()
    _print_json(state)
    return 0


def _cmd_stop(args: argparse.Namespace) -> int:
    client = _api_client(args)
    try:
        state = client.post("/api/v1/pipeline/stop")
    finally:
        client.close()
    _print_json(state)
    return 0


def _cmd_jobs(args: argparse.Namespace) -> int:
    client = _api_client(args)
    params: dict[str, Any] = {}
    if args.run:
        params["run_id"] = args.run
    if args.status:
        params["status"] = args.status
    if args.stage:
        params["stage"] = args.stage
    try:
        payload = client.get("/api/v1/jobs", params=params)
    finally:
        client.close()
    jobs = payload.get("jobs", [])
    if args.json:
        _print_json(jobs)
        return 0
    for job in jobs:
        error = str(job.get("error") or "")
        suffix = f" error={error[:80]}" if error else ""
        print(
            f"{job['job_id']} {job['status']:<9} stage={job['stage']:<10} "
            f"config={job['config_key']} attempt={job['attempt_no']}{suffix}"
        )
    return 0


def _cmd_job(args: argparse.Namespace) -> int:
    client = _api_client(args)
    try:
        detail = client.get(f"/api/v1/jobs/{args.job_id}")
    finally:
        client.close()
    _print_json(detail)
    return 0


def _post_job_action(args: argparse.Namespace, action: str) -> int:
    client = _api_client(args)
    try:
        result = client.post(f"/api/v1/jobs/{args.job_id}/{action}")
    finally:
        client.close()
    _print_json(result)
    return 0


def _cmd_logs(args: argparse.Namespace) -> int:
    client = _api_client(args)
    params: dict[str, Any] = {"since": args.since, "limit": args.limit}
    if args.job:
        params["job_id"] = args.job
    try:
        payload = client.get("/api/v1/logs", params=params)
    finally:
        client.close()
    if args.json:
        _print_json(payload)
        return 0
    for entry in payload.get("entries", []):
        text = str(entry.get("text") or "").rstrip()
        print(
            f"[{entry.get('ts')}] [{entry.get('worker_id') or '-'}] "
            f"[{entry.get('job_id') or '-'}] {text}"
        )
    print(f"last_id={payload.get('last_id')}")
    return 0


def _cmd_events(args: argparse.Namespace) -> int:
    url = args.url or os.environ.get("AUTOFLUID_API_URL", "").strip() or "http://127.0.0.1:8787"
    token = (
        args.token
        if getattr(args, "token", None) is not None
        else os.environ.get("AUTOFLUID_API_TOKEN", "").strip()
    )
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    params = {"since": args.since}
    count = 0
    with httpx.Client(base_url=url.rstrip("/"), headers=headers, timeout=httpx.Timeout(None, connect=10.0)) as client:
        with client.stream("GET", "/api/v1/events", params=params) as response:
            if response.status_code >= 400:
                raise CliError(f"HTTP {response.status_code}: {response.read().decode('utf-8', 'replace')}")
            for line in response.iter_lines():
                if not line.startswith("data: "):
                    continue
                print(line[len("data: ") :])
                count += 1
                if args.limit and count >= args.limit:
                    break
    return 0


def _cmd_workers(args: argparse.Namespace) -> int:
    client = _api_client(args)
    try:
        payload = client.get("/api/v1/workers")
    finally:
        client.close()
    workers = payload.get("workers", [])
    if args.json:
        _print_json(workers)
        return 0
    for worker in workers:
        status = "online" if worker.get("connected") else "offline"
        print(
            f"{worker['worker_id']:<12} {status:<7} caps={','.join(worker.get('capabilities', []))} "
            f"max_jobs={worker.get('max_jobs')} version={worker.get('version') or '-'}"
        )
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    client = _api_client(args)
    try:
        result = client.get("/api/v1/doctor")
    finally:
        client.close()
    _print_json(result)
    return 0 if result.get("ok") else 1


def _cmd_config_validate(args: argparse.Namespace) -> int:
    from autofluid.core.config import load_config

    config = load_config(args.config)
    stages = ", ".join(stage.name for stage in config.pipeline.stages)
    print(
        f"配置有效: pipeline={config.pipeline.id} stages=[{stages}] "
        f"workers={[worker.id for worker in config.workers]}"
    )
    return 0


def _cmd_config_get(args: argparse.Namespace) -> int:
    from autofluid.core.config import config_to_dict, load_config

    config = load_config(args.config)
    data = config_to_dict(config)
    if args.json:
        _print_json(data)
    else:
        import tomli_w

        print(tomli_w.dumps(data))
    return 0


def _cmd_config_schema(args: argparse.Namespace) -> int:
    from autofluid.core.config import config_schema_fields, load_config

    config = load_config(args.config)
    _print_json({"fields": config_schema_fields(config)})
    return 0


def _cmd_config_set(args: argparse.Namespace) -> int:
    from autofluid.core.config import (
        AutoFluidConfig,
        config_to_dict,
        load_config,
        resolve_config_path,
        save_config,
        set_value_at_path,
    )

    path = resolve_config_path(args.config)
    config = load_config(path)
    data = config_to_dict(config)
    try:
        value = json.loads(args.value)
    except json.JSONDecodeError:
        value = args.value
    set_value_at_path(data, args.path, value)
    try:
        new_config = AutoFluidConfig.model_validate(data)
    except Exception as exc:
        raise CliError(f"配置校验失败: {exc}") from exc
    save_config(new_config, path)
    print(f"已更新 {args.path} -> {args.value!r} ({path})")
    return 0


def _cmd_config_migrate(args: argparse.Namespace) -> int:
    import tomli_w

    from autofluid.core.config import config_to_dict, save_config
    from autofluid.migrate_config import migrate_legacy_config

    config, unmapped = migrate_legacy_config(args.source)
    if unmapped:
        print(
            "未自动映射（新 schema 不需要或需人工确认）的旧配置项:",
            file=sys.stderr,
        )
        for key in unmapped:
            print(f"  - {key}", file=sys.stderr)
    if args.dry_run or not args.output:
        print(tomli_w.dumps(config_to_dict(config)))
        return 0
    output_path = os.path.abspath(args.output)
    save_config(config, output_path)
    print(f"已写入新配置: {output_path}")
    return 0


def _cmd_migrate_legacy(args: argparse.Namespace) -> int:
    from autofluid.core.config import config_base_dir, load_config, resolve_config_path, resolve_path
    from autofluid.migrate_legacy import migrate_legacy_db
    from autofluid.store.database import SQLiteStore

    config_path = resolve_config_path(args.config)
    config = load_config(config_path)
    base = config_base_dir(config_path)
    data_dir = resolve_path(config.daemon.data_dir, base)
    os.makedirs(data_dir, exist_ok=True)
    store = SQLiteStore(os.path.join(data_dir, "state.db"))
    try:
        report = migrate_legacy_db(
            args.legacy_db,
            config=config,
            store=store,
            dry_run=args.dry_run,
        )
    finally:
        store.close()
    _print_json(report)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="autofluid", description="AutoFluid 控制面 CLI")
    parser.add_argument("--url", help="daemon API 地址 (默认 AUTOFLUID_API_URL 或 http://127.0.0.1:8787)")
    parser.add_argument("--token", help="API token (默认 AUTOFLUID_API_TOKEN)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve = subparsers.add_parser("serve", help="启动 daemon (API + 调度器)")
    serve.add_argument("--config", help="配置文件路径")
    serve.add_argument("--listen", help="监听地址 host:port")
    serve.set_defaults(func=_cmd_serve)

    agent = subparsers.add_parser("agent", help="启动 worker agent")
    agent.add_argument("--config", help="agent 引导配置路径")
    agent.add_argument("--agent-id")
    agent.add_argument("--daemon-url")
    agent.add_argument("--token")
    agent.set_defaults(func=_cmd_agent)

    for name, handler, help_text in (
        ("status", _cmd_status, "查看 daemon 状态"),
        ("start", _cmd_start, "启动/继续流水线"),
        ("pause", _cmd_pause, "暂停派发"),
        ("stop", _cmd_stop, "取消活跃任务并停止"),
    ):
        cmd = subparsers.add_parser(name, help=help_text)
        if name == "status":
            cmd.add_argument("--json", action="store_true")
        cmd.set_defaults(func=handler)

    jobs = subparsers.add_parser("jobs", help="列出当前批次任务")
    jobs.add_argument("--run")
    jobs.add_argument("--status")
    jobs.add_argument("--stage")
    jobs.add_argument("--json", action="store_true")
    jobs.set_defaults(func=_cmd_jobs)

    job = subparsers.add_parser("job", help="查看任务详情 (attempts/artifacts)")
    job.add_argument("job_id")
    job.set_defaults(func=_cmd_job)

    for name, action, help_text in (
        ("retry", "retry", "重试失败/取消任务"),
        ("cancel", "cancel", "取消任务及下游"),
        ("reset", "reset", "重置任务及下游并递增 generation"),
    ):
        cmd = subparsers.add_parser(name, help=help_text)
        cmd.add_argument("job_id")
        cmd.set_defaults(func=lambda args, a=action: _post_job_action(args, a))

    logs = subparsers.add_parser("logs", help="增量拉取任务日志")
    logs.add_argument("--since", type=int, default=0)
    logs.add_argument("--job")
    logs.add_argument("--limit", type=int, default=500)
    logs.add_argument("--json", action="store_true")
    logs.set_defaults(func=_cmd_logs)

    events = subparsers.add_parser("events", help="订阅 SSE 事件流")
    events.add_argument("--since", type=int, default=0)
    events.add_argument("--limit", type=int, default=0)
    events.set_defaults(func=_cmd_events)

    workers = subparsers.add_parser("workers", help="列出 worker 连接状态")
    workers.add_argument("--json", action="store_true")
    workers.set_defaults(func=_cmd_workers)

    doctor = subparsers.add_parser("doctor", help="daemon 自检")
    doctor.set_defaults(func=_cmd_doctor)

    config_parser = subparsers.add_parser("config", help="本地配置校验/查看/修改")
    config_sub = config_parser.add_subparsers(dest="config_command", required=True)
    validate = config_sub.add_parser("validate")
    validate.add_argument("--config")
    validate.set_defaults(func=_cmd_config_validate)
    get = config_sub.add_parser("get")
    get.add_argument("--config")
    get.add_argument("--json", action="store_true")
    get.set_defaults(func=_cmd_config_get)
    schema = config_sub.add_parser("schema")
    schema.add_argument("--config")
    schema.set_defaults(func=_cmd_config_schema)
    set_cmd = config_sub.add_parser("set")
    set_cmd.add_argument("path")
    set_cmd.add_argument("value")
    set_cmd.add_argument("--config")
    set_cmd.set_defaults(func=_cmd_config_set)
    migrate_cfg = config_sub.add_parser(
        "migrate-legacy", help="将旧版多节 TOML 转换为 v4 单一 schema"
    )
    migrate_cfg.add_argument("source")
    migrate_cfg.add_argument("--output")
    migrate_cfg.add_argument("--dry-run", action="store_true")
    migrate_cfg.set_defaults(func=_cmd_config_migrate)

    migrate = subparsers.add_parser("migrate-legacy", help="迁移旧 pipeline_state_*.db 到新 schema")
    migrate.add_argument("legacy_db")
    migrate.add_argument("--config")
    migrate.add_argument("--dry-run", action="store_true")
    migrate.set_defaults(func=_cmd_migrate_legacy)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except CliError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    except (FileNotFoundError, ValueError, KeyError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
