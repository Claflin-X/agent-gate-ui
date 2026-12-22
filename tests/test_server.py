import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import shutil
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import server


REPORT = {"version": 1, "cases": [{"case_id": "x", "passed": False,
          "blocker_failed": 1, "diagnostic_failed": 0,
          "assertions": [{"rule": "must_call", "severity": "blocker", "passed": False,
                          "expected": ["x"], "actual": [], "message": "missing"}]}]}


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        for folder in ("configs", "cases", "traces", "reports", "baselines"):
            (self.root / folder).mkdir()
        (self.root / "configs" / "c.json").write_text("{}", encoding="utf-8")
        (self.root / "cases" / "c.json").write_text("{}", encoding="utf-8")
        (self.root / "traces" / "t.json").write_text("{}", encoding="utf-8")
        self.pyz = self.root / "agent-gate.pyz"
        self.pyz.write_bytes(b"fixture")
        self.server = server.make_server(self.root, self.pyz, port=0, timeout=0.1)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def request(self, path, data=None, headers=None):
        request_headers = dict(headers or {})
        if data is not None:
            request_headers.setdefault("Content-Type", "application/json")
        req = Request(self.url + path, data=json.dumps(data).encode() if data else None,
                      headers=request_headers)
        try:
            with urlopen(req, timeout=2) as res:
                body = res.read()
                return res.status, json.loads(body) if "json" in res.headers.get("Content-Type", "") else body
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_binds_loopback_and_serves_api_and_static(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        status, data = self.request("/api/workspace")
        self.assertEqual(status, 200)

    def test_rejects_non_json_posts_before_writes_or_cli_calls(self):
        before = set(self.root.rglob("*"))
        with patch("server.subprocess.run") as run:
            for path, body in (("/api/import", {"files": [{"name": "new.json", "content": "{}"}]}),
                               ("/api/run", {"kind": "audit", "config": "configs/c.json",
                                              "cases": "cases/c.json", "traces": "traces/t.json"})):
                req = Request(self.url + path, data=json.dumps(body).encode(),
                              headers={"Content-Type": "text/plain"})
                with self.assertRaises(HTTPError) as caught:
                    urlopen(req, timeout=2)
                self.assertEqual(caught.exception.code, 415)
            run.assert_not_called()
        self.assertEqual(set(self.root.rglob("*")), before)

    def test_rejects_cross_origin_posts_and_accepts_same_origin_json(self):
        import_body = {"files": [{"name": "same.json", "content": "{}"}]}
        for origin in (f"http://127.0.0.1:{self.server.server_port + 1}", "https://example.com", "null"):
            status, _ = self.request("/api/import", import_body, {"Origin": origin})
            self.assertEqual(status, 403)
            self.assertFalse((self.root / ".ui-runs" / "imports").exists())
        status, result = self.request("/api/import", import_body,
                                      {"Origin": self.url, "Content-Type": "application/json; charset=utf-8"})
        self.assertEqual(status, 200)
        self.assertEqual(result["files"][0]["name"], "same.json")

    def test_rejects_invalid_host_and_fetch_site(self):
        body = {"files": [{"name": "blocked.json", "content": "{}"}]}
        for headers in ({"Host": "127.0.0.1:1"}, {"Sec-Fetch-Site": "cross-site"}):
            status, _ = self.request("/api/import", body, headers)
            self.assertEqual(status, 403)
        self.assertFalse((self.root / ".ui-runs" / "imports").exists())

    def test_legacy_workspace_constructor_and_api_remain_compatible(self):
        self.assertEqual(server.Workspace(self.root).root, self.root.resolve())
        status, data = self.request("/api/workspace")
        self.assertEqual(status, 200)
        self.assertEqual(Path(data["workspace"]), self.root.resolve())
        self.assertTrue(data["agent_gate_configured"])
        self.assertEqual(self.server.workspace.runs_dir, self.root / ".ui-runs")
        self.assertEqual(Path(data["workspace"]), self.root.resolve())
        status, _ = self.request("/")
        self.assertEqual(status, 200)

    def test_rejects_traversal_absolute_and_links(self):
        ws = server.Workspace(self.root)
        for candidate in ("../outside", "%252e%252e%252foutside", r"C:\outside", "/outside"):
            with self.assertRaises(server.BadRequest):
                ws.path(candidate)
        link = self.root / "cases" / "link.json"
        link.write_text("synthetic target", encoding="utf-8")
        real_is_symlink = Path.is_symlink
        with patch.object(Path, "is_symlink", lambda p: p.name == "link.json" or real_is_symlink(p)):
            with self.assertRaises(server.BadRequest):
                ws.path("cases/link.json")
        # Model Windows FILE_ATTRIBUTE_REPARSE_POINT deterministically as well.
        real_lstat = Path.lstat
        with patch.object(Path, "lstat", lambda p: SimpleNamespace(st_file_attributes=0x400) if p.name == "link.json" else real_lstat(p)), \
             patch.object(Path, "is_symlink", lambda p: False):
            with self.assertRaises(server.BadRequest):
                ws.path("cases/link.json")

    def test_cli_registration_rejects_linked_source_file(self):
        source = self.root / "linked-report.json"
        source.write_text(json.dumps(REPORT), encoding="utf-8")
        real_is_symlink = Path.is_symlink
        with patch.object(Path, "is_symlink", lambda p: p.name == "linked-report.json" or real_is_symlink(p)):
            with self.assertRaises(server.BadRequest):
                server.make_server(None, None, port=0, runs_dir=self.root / "runs",
                                   cli_paths={"report": source})

    def test_invalid_input_does_not_create_run_dir(self):
        with self.assertRaises(server.BadRequest):
            server.invoke_cli(server.Workspace(self.root), self.pyz, "audit",
                              {"config": "../oops", "cases": "cases/c.json", "traces": "traces/t.json"}, 1)
        self.assertFalse((self.root / ".ui-runs").exists())

    def test_cli_single_file_without_workspace_is_browse_only_and_allowlisted(self):
        source = self.root / "outside" / "hidden-report.json"
        source.parent.mkdir()
        source.write_text(json.dumps(REPORT), encoding="utf-8")
        runs = self.root / "isolated-runs"
        isolated = server.make_server(None, None, port=0, runs_dir=runs,
                                      cli_paths={"report": source})
        thread = threading.Thread(target=isolated.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{isolated.server_port}"
        try:
            with urlopen(url + "/api/workspace") as response:
                workspace = json.load(response)
            self.assertIsNone(workspace["workspace"])
            self.assertFalse(workspace["agent_gate_configured"])
            self.assertEqual(workspace["defaults"], {"report": "cli:report/hidden-report.json"})
            with urlopen(url + "/api/files?category=reports") as response:
                files = json.load(response)["files"]
            self.assertEqual(files, ["cli:report/hidden-report.json"])
            with urlopen(url + "/api/read?path=cli%3Areport%2Fhidden-report.json") as response:
                self.assertEqual(json.load(response)["data"], REPORT)
            for path in (source.as_posix(), "outside/hidden-report.json"):
                req = Request(url + "/api/read?path=" + __import__("urllib.parse").parse.quote(path, safe=""))
                with self.assertRaises(HTTPError) as caught:
                    urlopen(req)
                self.assertEqual(caught.exception.code, 400)
            body = json.dumps({"kind": "audit"}).encode()
            req = Request(url + "/api/run", data=body, headers={"Content-Type": "application/json"})
            with self.assertRaises(HTTPError) as caught:
                urlopen(req)
            self.assertEqual(caught.exception.code, 400)
            self.assertIn("仅支持浏览", json.load(caught.exception)["error"])
            self.assertFalse(runs.exists())
        finally:
            isolated.shutdown()
            isolated.server_close()
            thread.join(timeout=2)

    def test_cli_multiple_files_without_workspace_and_without_agent_gate(self):
        sources = self.root / "browse-files"
        sources.mkdir()
        cli = {}
        for role in ("report", "baseline", "trace", "config", "cases"):
            ext = "jsonl" if role in ("trace", "cases") else "json"
            path = sources / f"{role}.{ext}"
            path.write_text("{}\n" if ext == "jsonl" else "{}", encoding="utf-8")
            cli[role] = path
        isolated = server.make_server(None, None, port=0, runs_dir=self.root / "browse-runs", cli_paths=cli)
        try:
            self.assertEqual(isolated.workspace.defaults, {
                "report":"cli:report/report.json", "baseline":"cli:baseline/baseline.json",
                "trace":"cli:trace/trace.jsonl", "config":"cli:config/config.json",
                "cases":"cli:cases/cases.jsonl",
            })
            self.assertEqual(set(isolated.workspace.files("reports")), {"cli:report/report.json"})
            self.assertEqual(set(isolated.workspace.files("baselines")), {"cli:baseline/baseline.json"})
            self.assertIsNone(isolated.pyz)
        finally:
            isolated.server_close()

    @patch("server.subprocess.run")
    def test_cli_multiple_files_without_workspace_can_audit(self, run):
        sources = self.root / "direct"
        sources.mkdir()
        cli = {}
        content = {
            "config": '{"field_mapping":{}}',
            "cases": '{"case_id":"x","rules":{"must_call":["lookup"]}}\n',
            "trace": '{"case_id":"x","tool_calls":[{"name":"lookup"}]}\n',
        }
        before = {}
        for role, text in content.items():
            path = sources / f"{role}.{'jsonl' if role != 'config' else 'json'}"
            path.write_text(text, encoding="utf-8")
            cli[role] = path
            before[path] = hashlib.sha256(path.read_bytes()).hexdigest()
        runs = self.root / "no-workspace-runs"
        isolated = server.make_server(None, self.pyz, port=0, runs_dir=runs, cli_paths=cli)
        thread = threading.Thread(target=isolated.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{isolated.server_port}"
        def child(args, **kwargs):
            out = Path(args[args.index("--out") + 1])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(REPORT), encoding="utf-8")
            class Result: returncode=1; stdout=""; stderr=""
            return Result()
        run.side_effect = child
        try:
            with urlopen(url + "/api/workspace") as response:
                defaults = json.load(response)["defaults"]
            self.assertEqual(set(defaults), {"config", "cases", "trace"})
            body = json.dumps({"kind":"audit", "config":defaults["config"],
                               "cases":defaults["cases"], "traces":defaults["trace"]}).encode()
            req = Request(url + "/api/run", data=body, headers={"Content-Type":"application/json"})
            with urlopen(req) as response:
                payload = json.load(response)
            self.assertEqual(payload["return_code"], 1)
            self.assertTrue(payload["output"].startswith("runs/"))
            self.assertEqual(payload["report"], REPORT)
            self.assertTrue(isolated.workspace.path(payload["output"]).is_file())
            self.assertTrue(all(hashlib.sha256(path.read_bytes()).hexdigest() == digest for path, digest in before.items()))
        finally:
            isolated.shutdown()
            isolated.server_close()
            thread.join(timeout=2)

    def test_import_auto_classifies_and_reports_in_both_selectors(self):
        imported = [
            {"name":"candidate.json", "content":json.dumps(REPORT)},
            {"name":"candidate-diff.json", "content":json.dumps({"version":1,"changes":{"unchanged":[]}})},
            {"name":"trace.jsonl", "content":"{\"case_id\":\"x\",\"retrieved_ids\":[\"doc-a\"]}\n"},
            {"name":"cases.jsonl", "content":"{\"case_id\":\"x\",\"rules\":{\"must_call\":[\"lookup\"]}}\n"},
            {"name":"config.json", "content":"{\"field_mapping\":{}}"},
            {"name":"forced-role.json", "content":"{\"output\":\"trace shaped\"}", "role":"config"},
        ]
        status, result = self.request("/api/import", {"files": imported})
        self.assertEqual(status, 200)
        by_name = {item["name"]: item for item in result["files"]}
        self.assertEqual(by_name["candidate.json"]["role"], "report")
        self.assertEqual(set(by_name["candidate.json"]["categories"]), {"reports", "baselines"})
        self.assertEqual(by_name["candidate-diff.json"]["role"], "diff")
        self.assertEqual(by_name["trace.jsonl"]["role"], "trace")
        self.assertEqual(by_name["cases.jsonl"]["role"], "cases")
        self.assertEqual(by_name["config.json"]["role"], "config")
        self.assertEqual(by_name["forced-role.json"]["role"], "config")
        status, reports = self.request("/api/files?category=reports")
        self.assertEqual(status, 200)
        self.assertIn(by_name["candidate.json"]["path"], reports["files"])
        self.assertIn(by_name["candidate-diff.json"]["path"], reports["files"])
        status, baselines = self.request("/api/files?category=baselines")
        self.assertIn(by_name["candidate.json"]["path"], baselines["files"])
        status, read = self.request("/api/read?path=" + __import__("urllib.parse").parse.quote(by_name["candidate.json"]["path"], safe=""))
        self.assertEqual(status, 200)
        self.assertEqual(read["data"], REPORT)
        self.assertTrue((self.root / ".ui-runs" / "imports" / result["import_id"] / "manifest.json").is_file())

    def test_import_rejects_unsafe_names_unknown_content_and_oversize(self):
        for name, content in (("../escape.json", "{}"), ("C:\\escape.json", "{}"), ("unknown.json", '{"not_a_type":true}')):
            status, error = self.request("/api/import", {"files":[{"name":name,"content":content}]})
            self.assertEqual(status, 400)
            self.assertIn("error", error)
        status, error = self.request("/api/import", {"files":[{"name":"large.json","content":"x" * (20 * 1024 * 1024 + 1)}]})
        self.assertEqual(status, 413)
        self.assertFalse((self.root / ".ui-runs" / "imports").exists())

    def test_make_server_without_workspace_creates_isolated_temp_runs(self):
        isolated = server.make_server(port=0)
        try:
            self.assertIsNone(isolated.workspace.root)
            self.assertTrue(isolated.workspace.runs_dir.is_dir())
            self.assertNotEqual(isolated.workspace.runs_dir.resolve(), Path.cwd().resolve())
        finally:
            run_dir = isolated.workspace.runs_dir
            isolated.server_close()
            shutil.rmtree(run_dir, ignore_errors=True)

    def test_open_flag_and_old_workspace_cli_arguments_are_accepted(self):
        fake = SimpleNamespace(server_port=8765, workspace=SimpleNamespace(runs_dir=self.root / ".ui-runs"),
                               serve_forever=Mock(), server_close=Mock())
        with patch("server.make_server", return_value=fake) as make, patch("server.webbrowser.open") as open_browser:
            server.main(["--workspace", str(self.root), "--agent-gate", str(self.pyz), "--open"])
        make.assert_called_once()
        open_browser.assert_called_once_with("http://127.0.0.1:8765/")
        fake.serve_forever.assert_called_once()
        fake.server_close.assert_called_once()

    @patch("server.subprocess.run")
    def test_exit_one_renders_report_and_isolated_output(self, run):
        before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.rglob("*") if p.is_file()}
        def child(args, **kwargs):
            out = Path(kwargs["cwd"]) / args[args.index("--out") + 1]
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(REPORT), encoding="utf-8")
            class Result: returncode=1; stdout=""; stderr=""
            return Result()
        run.side_effect = child
        status, payload = self.request("/api/run", {"kind":"audit", "config":"configs/c.json",
                  "cases":"cases/c.json", "traces":"traces/t.json"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["return_code"], 1)
        self.assertEqual(payload["report"], REPORT)
        self.assertTrue((self.root / payload["output"]).is_file())
        after = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in before}
        self.assertEqual(before, after)
        self.assertEqual(len(list((self.root / ".ui-runs").iterdir())), 1)

    @patch("server.subprocess.run")
    def test_error_timeout_and_retry_recovery(self, run):
        class Error: returncode=2; stdout=""; stderr="bad input"
        run.side_effect = [Error(), __import__("subprocess").TimeoutExpired("x", .1)]
        body = {"kind":"audit", "config":"configs/c.json", "cases":"cases/c.json", "traces":"traces/t.json"}
        self.assertEqual(self.request("/api/run", body)[0], 422)
        status, err = self.request("/api/run", body)
        self.assertEqual(status, 504)
        self.assertTrue(err["retryable"])
        run.side_effect = None
        def child(args, **kwargs):
            out = Path(kwargs["cwd"]) / args[args.index("--out") + 1]
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(REPORT), encoding="utf-8")
            class Result: returncode=1; stdout=""; stderr=""
            return Result()
        run.side_effect = child
        self.assertEqual(self.request("/api/run", body)[0], 200)


if __name__ == "__main__":
    unittest.main()
