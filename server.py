"""Local-only static UI and narrowly scoped agent-gate adapter."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unicodedata
import urllib.parse
import uuid
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
MAX_RUN_BODY = 64 * 1024
MAX_IMPORT_FILE = 20 * 1024 * 1024
MAX_IMPORT_BODY = 132 * 1024 * 1024
REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
IMPORT_ROLES = {"report", "baseline", "diff", "trace", "config", "cases"}
FILE_CATEGORIES = {
    "configs": {".json"},
    "cases": {".json", ".jsonl"},
    "reports": {".json"},
    "baselines": {".json"},
    "traces": {".json", ".jsonl"},
}
ROLE_CATEGORIES = {
    "report": ("reports", "baselines"),
    "baseline": ("baselines",),
    "diff": ("reports",),
    "trace": ("traces",),
    "config": ("configs",),
    "cases": ("cases",),
}
CLI_ROLE_CATEGORIES = {
    **ROLE_CATEGORIES,
    "report": ("reports",),
}


class BadRequest(ValueError):
    pass


def _has_reparse(st):
    return bool(getattr(st, "st_file_attributes", 0) & REPARSE)


def _reject_link_components(path: Path):
    """Reject every existing symlink/reparse component without following it."""
    absolute = Path(os.path.abspath(os.fspath(path)))
    chain = []
    current = absolute
    while current != current.parent:
        chain.append(current)
        current = current.parent
    for component in reversed(chain):
        try:
            st = component.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise BadRequest(f"cannot inspect path component: {component.name}") from exc
        if component.is_symlink() or _has_reparse(st):
            raise BadRequest("links and reparse points are not allowed")
    return absolute


def _existing_file(value, label):
    if not isinstance(value, (str, os.PathLike)) or not str(value).strip():
        raise BadRequest(f"{label} must be a file path")
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    candidate = _reject_link_components(candidate)
    try:
        st = candidate.lstat()
    except OSError as exc:
        raise BadRequest(f"{label} does not exist or cannot be read") from exc
    if not stat.S_ISREG(st.st_mode) or _has_reparse(st):
        raise BadRequest(f"{label} must be a regular, non-linked file")
    return candidate.resolve(strict=True)


def _safe_name(value):
    if not isinstance(value, str):
        raise BadRequest("file name must be text")
    name = unicodedata.normalize("NFC", value)
    if (not name or name in (".", "..") or name != name.strip()
            or name.endswith((".", " ")) or "/" in name or "\\" in name
            or Path(name).name != name or re.search(r'[<>:"|?*%\x00-\x1f]', name)):
        raise BadRequest(f"illegal file name: {value!r}")
    stem = name.split(".", 1)[0].upper()
    if stem in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        raise BadRequest(f"reserved file name: {value!r}")
    if Path(name).suffix.lower() not in (".json", ".jsonl"):
        raise BadRequest("only .json and .jsonl files can be imported")
    return name


def _parse_import(name, content):
    try:
        if Path(name).suffix.lower() == ".jsonl":
            rows = [json.loads(line) for line in content.splitlines() if line.strip()]
            if not rows:
                raise ValueError("no JSONL records")
        else:
            parsed = json.loads(content)
            rows = parsed if isinstance(parsed, list) else [parsed]
            if not rows:
                raise ValueError("empty JSON array")
    except (ValueError, RecursionError) as exc:
        raise BadRequest(f"{name}: invalid UTF-8 JSON/JSONL: {exc}") from exc
    return rows


def _auto_import_role(name, rows):
    if Path(name).suffix.lower() == ".jsonl":
        if any(isinstance(row, dict) and ("tool_calls" in row or "retrieved_ids" in row or "output" in row) for row in rows):
            return "trace"
        if any(isinstance(row, dict) and ("rules" in row or "assertions" in row) for row in rows):
            return "cases"
        raise BadRequest(f"{name}: cannot identify JSONL as a trace or case file")
    if any(isinstance(row, dict) and ("tool_calls" in row or "retrieved_ids" in row or "output" in row) for row in rows):
        return "trace"
    if len(rows) != 1 or not isinstance(rows[0], dict):
        if any(isinstance(row, dict) and ("rules" in row or "assertions" in row) for row in rows):
            return "cases"
        raise BadRequest(f"{name}: cannot identify this JSON array")
    data = rows[0]
    if "changes" in data:
        return "diff"
    if isinstance(data.get("cases"), list):
        return "report"
    if any(key in data for key in ("tool_calls", "retrieved_ids", "output")):
        return "trace"
    if "rules" in data or "assertions" in data:
        return "cases"
    allowed = {"field_mapping", "preset", "target"}
    if set(data).issubset(allowed):
        if "field_mapping" in data and not isinstance(data["field_mapping"], dict):
            raise BadRequest(f"{name}: invalid config field_mapping")
        if "preset" in data and not isinstance(data["preset"], str):
            raise BadRequest(f"{name}: invalid config preset")
        if "target" in data and not isinstance(data["target"], dict):
            raise BadRequest(f"{name}: invalid config target")
        return "config"
    raise BadRequest(f"{name}: file type not recognized; choose a role or use a supported agent-gate JSON structure")


class Workspace:
    """Path broker for a fixed workspace, CLI allowlist, and imported files."""

    def __init__(self, root: Path | None, runs_dir: Path | None = None, cli_files=None, agent_gate=None):
        self.root = Path(root).resolve(strict=True) if root is not None else None
        if self.root is not None and not self.root.is_dir():
            raise ValueError("workspace must be a directory")
        if runs_dir is None:
            if self.root is not None:
                runs_dir = self.root / ".ui-runs"
            else:
                runs_dir = Path(tempfile.mkdtemp(prefix="agent-gate-ui-runs-"))
        runs_path = Path(runs_dir).expanduser()
        if not runs_path.is_absolute():
            runs_path = Path.cwd() / runs_path
        runs_path = _reject_link_components(runs_path)
        self.runs_dir = runs_path.resolve(strict=False)
        self.agent_gate = Path(agent_gate).resolve(strict=True) if agent_gate is not None else None
        self.cli_files = {}
        self.defaults = {}
        for role, path in (cli_files or {}).items():
            if role not in ("report", "baseline", "trace", "config", "cases"):
                raise ValueError(f"unsupported CLI file role {role}")
            checked = _existing_file(path, f"--{role}")
            name = _safe_name(checked.name)
            ref = f"cli:{role}/{name}"
            self.cli_files[ref] = checked
            self.defaults[role] = ref

    @staticmethod
    def _components(base: Path, relative: str, *, must_exist: bool, directory: bool):
        if not relative or "\x00" in relative:
            raise BadRequest("path must be a nonempty relative path")
        parts = relative.replace("\\", "/").split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise BadRequest("path traversal or empty component")
        base = Path(os.path.abspath(os.fspath(base)))
        current = base
        try:
            base_st = current.lstat()
            if current.is_symlink() or _has_reparse(base_st):
                raise BadRequest("links and reparse points are not allowed")
        except FileNotFoundError:
            pass
        for part in parts:
            current = current / part
            try:
                st = current.lstat()
            except FileNotFoundError:
                if must_exist:
                    raise BadRequest("path does not exist")
                continue
            if current.is_symlink() or _has_reparse(st):
                raise BadRequest("links and reparse points are not allowed")
        resolved = current.resolve(strict=must_exist)
        if resolved != base and base not in resolved.parents:
            raise BadRequest("path escapes allowed root")
        if must_exist and directory and not resolved.is_dir():
            raise BadRequest("expected a directory")
        if must_exist and not directory and not resolved.is_file():
            raise BadRequest("expected a file")
        return resolved

    def path(self, value: str, *, must_exist=True, directory=False) -> Path:
        if not isinstance(value, str) or not value or "\x00" in value:
            raise BadRequest("path must be a nonempty relative path")
        decoded = value
        for _ in range(5):
            newer = urllib.parse.unquote(decoded)
            if newer == decoded:
                break
            decoded = newer
        if decoded in self.cli_files:
            if directory:
                raise BadRequest("CLI virtual files are not directories")
            return self.cli_files[decoded]
        if decoded.startswith("cli:"):
            raise BadRequest("CLI virtual file is not in the startup allowlist")
        if decoded.startswith(("/", "\\")) or (len(decoded) >= 2 and decoded[1] == ":"):
            raise BadRequest("absolute paths are not allowed")
        normalized = decoded.replace("\\", "/")
        if normalized.startswith("imports/"):
            return self._components(self.runs_dir, normalized, must_exist=must_exist, directory=directory)
        if normalized.startswith("runs/"):
            if self.root is not None:
                # A workspace run is addressed through its existing .ui-runs tree.
                return self._components(self.root, ".ui-runs/" + normalized[len("runs/"):], must_exist=must_exist, directory=directory)
            return self._components(self.runs_dir, normalized[len("runs/"):], must_exist=must_exist, directory=directory)
        if normalized.startswith(".ui-runs/"):
            if self.root is not None:
                return self._components(self.root, normalized, must_exist=must_exist, directory=directory)
            return self._components(self.runs_dir, normalized, must_exist=must_exist, directory=directory)
        if self.root is None:
            raise BadRequest("only startup CLI files and imported files are readable without --workspace")
        return self._components(self.root, normalized, must_exist=must_exist, directory=directory)

    def output_path(self, run_id):
        return self.runs_dir / run_id / "report.json"

    def output_ref(self, run_id):
        if self.root is not None:
            return f".ui-runs/{run_id}/report.json"
        return f"runs/{run_id}/report.json"

    def _import_manifest(self):
        root = self.runs_dir / "imports"
        if self._is_link(root) or not root.is_dir():
            return
        for base, dirs, names in os.walk(root, followlinks=False):
            folder = Path(base)
            dirs[:] = [d for d in dirs if not self._is_link(folder / d)]
            if folder == root:
                for import_id in dirs:
                    manifest = folder / import_id / "manifest.json"
                    if self._is_link(manifest) or not manifest.is_file():
                        continue
                    try:
                        data = json.loads(manifest.read_text(encoding="utf-8"))
                        for item in data.get("files", []):
                            name = _safe_name(item.get("name"))
                            categories = item.get("categories", [])
                            path = f"imports/{import_id}/{name}"
                            file_path = folder / import_id / name
                            if (not self._is_link(file_path) and file_path.is_file()
                                    and isinstance(categories, list)):
                                yield path, categories
                    except (OSError, ValueError, TypeError, AttributeError):
                        continue
            dirs[:] = []

    def files(self, category):
        if category not in FILE_CATEGORIES:
            raise BadRequest("unknown file category")
        found = set()
        if self.root is not None:
            for base, dirs, names in os.walk(self.root, followlinks=False):
                here = Path(base)
                dirs[:] = [d for d in dirs if d != ".ui-runs" and not self._is_link(here / d)]
                for name in names:
                    path = here / name
                    rel = path.relative_to(self.root)
                    folder = rel.parts[0].lower() if len(rel.parts) > 1 else ""
                    if (path.suffix.lower() in FILE_CATEGORIES[category] and not self._is_link(path)
                            and (folder == category.rstrip("s") or folder == category)):
                        found.add(rel.as_posix())
        for ref, path in self.cli_files.items():
            role = ref[4:].split("/", 1)[0]
            if category in CLI_ROLE_CATEGORIES[role] and path.suffix.lower() in FILE_CATEGORIES[category]:
                found.add(ref)
        for ref, categories in self._import_manifest():
            if category in categories:
                path = self.path(ref)
                if path.suffix.lower() in FILE_CATEGORIES[category]:
                    found.add(ref)
        return sorted(found)

    @staticmethod
    def _is_link(path):
        try:
            st = path.lstat()
            return path.is_symlink() or _has_reparse(st)
        except OSError:
            return True

    def import_files(self, files):
        if not isinstance(files, list) or not files:
            raise BadRequest("files must be a nonempty array")
        prepared = []
        seen = set()
        for item in files:
            if not isinstance(item, dict):
                raise BadRequest("each file must be an object")
            name = _safe_name(item.get("name"))
            if name in seen:
                raise BadRequest(f"duplicate file name in import: {name}")
            seen.add(name)
            content = item.get("content")
            if not isinstance(content, str):
                raise BadRequest(f"{name}: content must be UTF-8 text")
            encoded = content.encode("utf-8")
            if len(encoded) > MAX_IMPORT_FILE:
                raise ImportTooLarge(f"{name}: file exceeds 20 MiB")
            rows = _parse_import(name, content)
            role = item.get("role")
            if role is not None and (not isinstance(role, str) or role not in IMPORT_ROLES):
                raise BadRequest(f"{name}: unsupported import role {role!r}")
            if role is None:
                role = _auto_import_role(name, rows)
            categories = list(ROLE_CATEGORIES[role])
            for category in categories:
                if Path(name).suffix.lower() not in FILE_CATEGORIES[category]:
                    raise BadRequest(f"{name}: extension is not valid for {role}")
            prepared.append({"name": name, "content": encoded, "role": role, "categories": categories})

        self._ensure_runs_dir()
        import_id = uuid.uuid4().hex
        folder = self.runs_dir / "imports" / import_id
        _reject_link_components(folder)
        folder.mkdir(parents=True, exist_ok=False)
        try:
            for item in prepared:
                destination = folder / item["name"]
                with destination.open("xb") as stream:
                    stream.write(item["content"])
            manifest = {"files": [{"name": item["name"], "role": item["role"], "categories": item["categories"]} for item in prepared]}
            with (folder / "manifest.json").open("x", encoding="utf-8") as stream:
                json.dump(manifest, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
        except OSError:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return {"import_id": import_id, "files": [
            {"name": item["name"], "path": f"imports/{import_id}/{item['name']}",
             "role": item["role"], "categories": item["categories"]}
            for item in prepared
        ]}

    def _ensure_runs_dir(self):
        _reject_link_components(self.runs_dir)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        _reject_link_components(self.runs_dir)


class ImportTooLarge(BadRequest):
    pass


def _safe_error(workspace, value):
    message = str(value)
    for ref, path in workspace.cli_files.items():
        message = message.replace(str(path), ref)
        message = message.replace(str(path.parent), "[CLI file directory]")
    return message


def invoke_cli(workspace: Workspace, pyz: Path | None, kind: str, data: dict, timeout: float):
    if pyz is None:
        raise BadRequest("未配置 --agent-gate，当前仅支持浏览")
    if kind == "audit":
        keys = ("config", "cases", "traces")
    elif kind == "diff":
        keys = ("baseline", "current")
    else:
        raise BadRequest("unsupported run kind")
    resolved = {}
    for key in keys:
        if not isinstance(data.get(key), str):
            raise BadRequest(f"missing relative path: {key}")
        resolved[key] = workspace.path(data[key])
    run_id = uuid.uuid4().hex
    rel_out = workspace.output_ref(run_id)
    out = workspace.output_path(run_id)
    workspace._ensure_runs_dir()
    _reject_link_components(out.parent)
    out.parent.mkdir(parents=True, exist_ok=False)
    if kind == "audit":
        args = ["audit", "--config", str(resolved["config"]), "--cases", str(resolved["cases"]),
                "--traces", str(resolved["traces"]), "--format", "json", "--out", str(out), "--redact"]
    else:
        args = ["diff", "--baseline", str(resolved["baseline"]), "--current", str(resolved["current"]),
                "--format", "json", "--out", str(out)]
    try:
        proc = subprocess.run([sys.executable, str(pyz), *args], cwd=workspace.root or workspace.runs_dir,
                              shell=False, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"agent-gate timed out after {timeout:g}s")
    if proc.returncode not in (0, 1):
        try:
            out.unlink(missing_ok=True)
            out.parent.rmdir()
        except OSError:
            pass
        raise RuntimeError(_safe_error(workspace, proc.stderr or proc.stdout or f"agent-gate exited {proc.returncode}").strip())
    try:
        report = json.loads(out.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(_safe_error(workspace, f"agent-gate produced no valid report: {exc}")) from exc
    return {"run_id": run_id, "return_code": proc.returncode,
            "output": rel_out, "report": report}


class Handler(SimpleHTTPRequestHandler):
    server_version = "agent-gate-ui/1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC), **kwargs)

    def log_message(self, fmt, *args):
        pass

    def send_json(self, status, value):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def request_rejection(self, *, require_json=False):
        port = self.server.server_port
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return 403, "Host is not allowed"
        origin = self.headers.get("Origin")
        allowed_origins = (f"http://127.0.0.1:{port}", f"http://localhost:{port}")
        if origin is not None and origin not in allowed_origins:
            return 403, "Origin is not allowed"
        fetch_site = self.headers.get("Sec-Fetch-Site")
        if fetch_site is not None and fetch_site not in ("same-origin", "none"):
            return 403, "Sec-Fetch-Site is not allowed"
        if require_json:
            content_type = self.headers.get("Content-Type", "")
            if not re.fullmatch(
                    r"\s*application/json\s*(?:;\s*charset\s*=\s*(?:\"[^\"]*\"|[^;\s]+)\s*)?",
                    content_type, re.IGNORECASE):
                return 415, "Content-Type must be application/json"
        return None

    def read_json_body(self, limit):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise BadRequest("invalid Content-Length") from exc
        if not 0 < length <= limit:
            raise ImportTooLarge("request exceeds allowed size") if limit == MAX_IMPORT_BODY else BadRequest("invalid request size")
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise BadRequest(f"request must be UTF-8 JSON: {exc}") from exc

    def do_GET(self):
        rejection = self.request_rejection()
        if rejection:
            self.send_json(rejection[0], {"error": rejection[1]})
            return
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/api/workspace":
            workspace = self.server.workspace
            self.send_json(200, {
                "workspace": str(workspace.root) if workspace.root else None,
                "runs_dir": str(workspace.runs_dir),
                "defaults": workspace.defaults,
                "agent_gate_configured": self.server.pyz is not None,
            })
        elif parsed.path == "/api/files":
            try:
                q = urllib.parse.parse_qs(parsed.query)
                self.send_json(200, {"files": self.server.workspace.files(q.get("category", [""])[0])})
            except BadRequest as exc:
                self.send_json(400, {"error": str(exc)})
        elif parsed.path == "/api/read":
            ref = ""
            try:
                q = urllib.parse.parse_qs(parsed.query)
                ref = q.get("path", [""])[0]
                path = self.server.workspace.path(ref)
                text = path.read_text(encoding="utf-8-sig")
                raw = ([json.loads(line) for line in text.splitlines() if line.strip()]
                       if path.suffix.lower() == ".jsonl" else json.loads(text))
                self.send_json(200, {"path": ref, "data": raw})
            except (BadRequest, OSError, UnicodeError, ValueError, RecursionError) as exc:
                message = "selected CLI file is no longer readable" if ref.startswith("cli:") else str(exc)
                self.send_json(400, {"error": message})
        else:
            super().do_GET()

    def do_POST(self):
        rejection = self.request_rejection(require_json=True)
        if rejection:
            self.send_json(rejection[0], {"error": rejection[1]})
            return
        if self.path == "/api/import":
            try:
                data = self.read_json_body(MAX_IMPORT_BODY)
                if not isinstance(data, dict) or set(data) != {"files"}:
                    raise BadRequest("expected {files: [...]} payload")
                result = self.server.workspace.import_files(data["files"])
                self.send_json(200, result)
            except ImportTooLarge as exc:
                self.send_json(413, {"error": str(exc)})
            except BadRequest as exc:
                self.send_json(400, {"error": str(exc)})
            except OSError as exc:
                self.send_json(500, {"error": f"import could not be stored: {exc}"})
            return
        if self.path != "/api/run":
            self.send_json(404, {"error": "not found"})
            return
        try:
            data = self.read_json_body(MAX_RUN_BODY)
            if not isinstance(data, dict):
                raise BadRequest("expected JSON object")
            result = invoke_cli(self.server.workspace, self.server.pyz, data.get("kind"), data,
                                self.server.timeout)
            self.send_json(200, result)
        except BadRequest as exc:
            self.send_json(400, {"error": str(exc)})
        except TimeoutError as exc:
            self.send_json(504, {"error": str(exc), "retryable": True})
        except (KeyError, TypeError, ValueError, RuntimeError, OSError) as exc:
            self.send_json(422, {"error": str(exc), "retryable": True})


def make_server(workspace=None, pyz=None, port=8765, timeout=60, runs_dir=None, cli_paths=None):
    root = Path(workspace) if workspace is not None else None
    if root is not None:
        effective_runs = root / ".ui-runs"
    elif runs_dir is not None:
        effective_runs = Path(runs_dir)
    else:
        effective_runs = Path(tempfile.mkdtemp(prefix="agent-gate-ui-runs-"))
    checked_pyz = _existing_file(pyz, "--agent-gate") if pyz is not None else None
    workspace_context = Workspace(root, effective_runs, cli_paths, checked_pyz)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.workspace = workspace_context
    server.pyz = checked_pyz
    server.timeout = timeout
    return server


def main(argv=None):
    if sys.version_info < (3, 10):
        raise SystemExit("agent-gate UI requires Python 3.10 or newer")
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", help="fixed workspace root; existing mode remains unchanged")
    parser.add_argument("--agent-gate", help="path to agent-gate.pyz; omitted means browse-only")
    parser.add_argument("--report", help="read-only report file shown as current report")
    parser.add_argument("--baseline", help="read-only baseline report file")
    parser.add_argument("--trace", help="read-only trace file")
    parser.add_argument("--config", help="read-only audit config file")
    parser.add_argument("--cases", help="read-only cases file")
    parser.add_argument("--runs-dir", help="isolated output directory used when --workspace is omitted")
    parser.add_argument("--open", action="store_true", help="open the local page after the server socket is ready")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--timeout", type=float, default=60)
    args = parser.parse_args(argv)
    if args.workspace and args.runs_dir:
        parser.error("--runs-dir is used only without --workspace; workspace mode always writes under <workspace>/.ui-runs")
    cli_paths = {role: path for role, path in (
        ("report", args.report), ("baseline", args.baseline), ("trace", args.trace),
        ("config", args.config), ("cases", args.cases),
    ) if path is not None}
    server = make_server(args.workspace, args.agent_gate, args.port, args.timeout, args.runs_dir, cli_paths)
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"agent-gate UI: {url}")
    print(f"agent-gate UI runs: {server.workspace.runs_dir}")
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
