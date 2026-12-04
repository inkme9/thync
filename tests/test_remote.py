"""A hub thync showing sessions another machine's thync serves at /sessions.json (export.py, sources/remote.py)."""
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

os.environ["THYNC_HOME"] = tempfile.mkdtemp()

from thync import ask, export, graph, server  # noqa: E402
from thync.sources import remote  # noqa: E402
from thync.config import RUNNING_STALE_SEC as RUNNING_STALE  # noqa: E402
from thync.sources.claude_code import Session  # noqa: E402


def iso(ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - ago))


def session_log(folder: Path, sid: str, cwd: str, ask_id: str = "") -> Session:
    lines = [
        {"type": "user", "timestamp": iso(7200), "cwd": cwd, "gitBranch": "abc-12-audit",
         "message": {"content": "첫 요청"}},
        {"type": "user", "timestamp": iso(600), "cwd": cwd, "message": {"content": "감사 로그 고쳐줘"}},
        {"type": "assistant", "timestamp": iso(60), "message": {"stop_reason": "tool_use", "content": [
            {"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": f"{cwd}/audit.py"}}]}},
    ]
    if ask_id:
        lines.append({"type": "assistant", "timestamp": iso(30), "message": {"stop_reason": "tool_use", "content": [
            {"type": "tool_use", "id": ask_id, "name": "AskUserQuestion",
             "input": {"questions": [{"question": "어느 쪽?", "options": [{"label": "A"}, {"label": "B"}]}]}}]}})
    path = folder / f"{sid}.jsonl"
    path.write_text("".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) + "\n" for x in lines))
    s = Session(path)
    s.update()
    return s


class RemoteThync:
    """A real thync HTTP server standing in for the one on the remote machine (the tunnel's far end)."""

    def __init__(self, sessions):
        self.sessions = sessions
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.port = self.httpd.server_address[1]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class HubTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.remote_session = session_log(self.dir, "aaaa-remote", "/home/me/work/app", ask_id="q-remote")
        sessions = [(self.remote_session, time.time() - 30, 1)]
        self.patches = [
            mock.patch.object(server, "TOKEN", "secret"),
            mock.patch.object(export, "load_sessions", return_value=sessions),
            mock.patch.object(export, "SESSIONS", True),
            mock.patch.object(export, "profile_of", return_value="회사"),
        ]
        for p in self.patches:
            p.start()
        self.far = RemoteThync(sessions)
        self.r = remote.Remote({"name": "devbox1", "ssh": "devbox1", "port": 8765, "thync_home": "~/.thync"})
        self.r.local_port, self.r.token = self.far.port, "secret"
        remote._remotes[:] = [self.r]

    def tearDown(self):
        remote._remotes.clear()
        self.far.close()
        for p in self.patches:
            p.stop()

    def test_fetch_reads_sessions_then_skips_an_unchanged_body(self):
        self.r.fetch()
        self.assertTrue(self.r.ok)
        [s] = self.r.sessions
        self.assertEqual((s.host, s.id, s.repo, s.profile, s.subs), ("devbox1", "aaaa-remote", "app", "회사", 1))
        self.assertEqual(s.waiting["id"], "q-remote")
        etag = self.r.etag
        self.assertTrue(etag)
        status, _, _ = self.r.request("/sessions.json?days=30", etag=etag)
        self.assertEqual(status, 304)
        self.r.fetch()  # 304 keeps what it had
        self.assertEqual(len(self.r.sessions), 1)

    def test_wrong_token_is_reported_and_dropped(self):
        self.r.token = "wrong"
        with self.assertRaises(remote.RemoteError):
            self.r.fetch()
        self.assertEqual(self.r.token, "")

    def test_remote_sessions_join_the_hub_brain(self):
        self.r.fetch()
        local = session_log(self.dir, "bbbb-local", "/Users/me/tool/thync")
        with mock.patch.multiple(graph, SESSIONS=True, SOURCES={"claude_code"}), \
                mock.patch.object(graph, "load_sessions", return_value=[(local, time.time() - 30, 0)]):
            g = graph.build_graph(7)
        nodes = {n["id"]: n for n in g["nodes"]}
        far, near = nodes["session:aaaa-remote"], nodes["session:bbbb-local"]
        self.assertEqual((far["detail"]["host"], far["profile"], far["detail"]["repo"]), ("devbox1", "회사", "app"))
        self.assertEqual(near["detail"]["host"], "")
        # Files are per machine; the remote's live subagent keeps its session working.
        self.assertIn("file:devbox1:/home/me/work/app/audit.py", nodes)
        self.assertIn("file:/Users/me/tool/thync/audit.py", nodes)
        self.assertTrue(far["detail"]["claude_working"] is False)  # waiting on my answer is my turn
        self.assertEqual(far["detail"]["waiting"]["id"], "q-remote")
        self.assertEqual(g["hosts"], [{"name": "devbox1", "ok": True, "error": "", "seen": int(self.r.seen)}])
        self.assertTrue(any(a.get("host") == "devbox1" for a in g["activity"]))

    def test_status_tells_the_desktop_which_sessions_work_wait_or_ended(self):
        self.r.fetch()
        local = session_log(self.dir, "bbbb-local", "/Users/me/tool/thync")

        def sessions(ago=30):
            with mock.patch.multiple(graph, SESSIONS=True, SOURCES={"claude_code"}), \
                    mock.patch.object(graph, "load_sessions", return_value=[(local, time.time() - ago, 0)]):
                return {x["session"]: x for x in server.status_of(graph.build_graph(7))["sessions"]}

        active = sessions()
        self.assertEqual({sid: (s["state"], s["source"]) for sid, s in active.items()},
                         {"session:aaaa-remote": ("waiting", "claude_code"), "session:bbbb-local": ("working", "claude_code")})
        with local.path.open("a") as f:  # Claude ends its turn
            f.write(json.dumps({"type": "assistant", "timestamp": iso(5),
                                "message": {"stop_reason": "end_turn", "content": []}}, separators=(",", ":")) + "\n")
        local.update()
        self.assertEqual(sessions()["session:bbbb-local"]["state"], "ended")
        local.claude_turn = True  # Claude's turn, but the log went quiet
        self.assertEqual(sessions(RUNNING_STALE + 1)["session:bbbb-local"]["state"], "stalled")

    def test_unreachable_remote_keeps_sessions_but_not_as_working(self):
        self.r.fetch()
        self.r.down("thync 가 응답하지 않음")
        [s] = self.r.sessions
        self.assertEqual((s.subs, s.claude_turn, s.answerable), (0, False, False))
        self.assertEqual(remote.status()[0]["ok"], False)

    def test_answer_reaches_the_machine_whose_hook_holds_the_question(self):
        self.r.fetch()
        ask.poll("q-remote")  # the remote's question hook is polling its own thync for this id
        self.assertIs(remote.owner_of_question("q-remote"), self.r)
        status, _ = self.r.post("/answer", {"id": "q-remote", "answers": ["A"]})
        self.assertEqual(status, 204)
        self.assertEqual(ask.poll("q-remote"), ["A"])

    def test_a_question_only_the_hook_knows_reaches_the_hub_and_gets_its_answer(self):
        # Claude Code logs the question only after the hook returns; the hook announces it with POST /ask.
        quiet = session_log(self.dir, "dddd-quiet", "/home/me/work/app")
        with mock.patch.object(export, "load_sessions", return_value=[(quiet, time.time() - 5, 0)]):
            self.r.fetch()
            self.assertIsNone(self.r.sessions[0].waiting)  # the log alone shows nothing
            status, _ = self.r.post("/ask", {"id": "q-hook", "session": "dddd-quiet",
                                             "questions": [{"question": "어느 색?", "options": [{"label": "빨강"}]}]})
            self.assertEqual(status, 204)
            self.r.fetch()
        [s] = self.r.sessions
        self.assertEqual((s.waiting["id"], s.waiting["questions"][0]["options"], s.answerable), ("q-hook", ["빨강"], True))
        self.assertIs(remote.owner_of_question("q-hook"), self.r)
        status, _ = self.r.post("/answer", {"id": "q-hook", "answers": ["빨강"]})
        self.assertEqual(status, 204)
        self.assertEqual(ask.poll("q-hook"), ["빨강"])  # what the hook on that machine collects
        self.assertIsNone(ask.held_for("dddd-quiet"))  # answered: no longer shown as waiting

    def test_forwarded_handoff_uses_the_node_it_is_sent(self):
        self.r.fetch()
        node = {"id": "pr:https://github.com/o/r/pull/3", "roles": ["sent"],
                "detail": {"url": "https://github.com/o/r/pull/3", "repo": "r"}}
        shown = {"url": node["detail"]["url"], "workflow": "concord:pr-to-merge", "profile": "p", "login": "me"}
        with mock.patch.object(server, "HANDOFF", True), mock.patch.object(server, "REFLEX_HOST", ""), \
                mock.patch.object(server, "plan_reflex", return_value=(200, shown)) as plan, \
                mock.patch.object(server, "start_reflex", return_value=(202, "시작했어요")) as start:
            checked = self.r.post(server.FORWARDED_REFLEX, {"node": node, "check": True, "plan": None, "listed": "p"})
            self.assertEqual(start.call_count, 0)  # a check starts nothing
            status, reply = self.r.post(server.FORWARDED_REFLEX, {"node": node, "check": False, "plan": shown, "listed": "p"})
        self.assertEqual(checked, (200, {"plan": shown}))
        self.assertEqual((plan.call_args.args[0]["detail"]["url"], plan.call_args.args[1]), (node["detail"]["url"], "p"))
        self.assertEqual((status, reply["message"]), (202, "시작했어요"))
        self.assertEqual(start.call_args.args, (start.call_args.args[0], shown, "p"))  # the hub's listing profile

    def test_hub_sends_a_handoff_on_once_and_never_runs_it_itself(self):
        self.r.fetch()
        node = {"id": "pr:https://github.com/o/r/pull/3", "name": "r #3", "kind": "source", "roles": ["review"],
                "detail": {"url": "https://github.com/o/r/pull/3", "repo": "r"}}
        hub = RemoteThync([])
        try:
            sent = []

            def post(path, body, timeout=15):
                sent.append((path, body, timeout))
                return 202, {"message": "시작했어요"}

            with mock.patch.object(server, "REFLEX_HOST", "devbox1"), mock.patch.object(server, "HANDOFF", True), \
                    mock.patch.object(server, "build_graph", return_value={"nodes": [node]}), \
                    mock.patch.object(server.github, "account_for", return_value="work"), \
                    mock.patch.object(self.r, "post", post), \
                    mock.patch.object(server, "start_reflex") as start, mock.patch.object(server, "plan_reflex") as plan:
                status, reply = self.call(hub, {"id": node["id"], "plan": {"login": "me"}})
                self.assertEqual((status, reply["message"]), (202, "devbox1: 시작했어요"))
                # With the profile that lists the PR on the hub, which the far end must run as.
                self.assertEqual(sent, [(server.FORWARDED_REFLEX, {"node": node, "check": False, "plan": {"login": "me"}, "listed": "work"},
                                         server.REFLEX_FORWARD_SEC)])
                self.r.ok, self.r.error = False, "연결 끊김"
                with mock.patch.object(self.r, "post", remote.Remote.post.__get__(self.r)):
                    status, reply = self.call(hub, {"id": node["id"], "check": True})
                self.assertEqual((status, reply["message"]), (503, "devbox1 에 연결되어 있지 않아요 (연결 끊김)"))
            self.assertEqual((start.call_count, plan.call_count), (0, 0))  # never run on the hub
        finally:
            hub.close()

    def test_handoff_with_the_feature_off_or_a_failed_forward_starts_nothing(self):
        self.r.fetch()
        node = {"id": "pr:https://github.com/o/r/pull/3", "roles": ["sent"],
                "detail": {"url": "https://github.com/o/r/pull/3", "repo": "r"}}
        with mock.patch.object(server, "HANDOFF", False), mock.patch.object(server, "REFLEX_HOST", ""), \
                mock.patch.object(server, "start_reflex") as start, mock.patch.object(server, "plan_reflex") as plan:
            self.assertEqual(self.r.post("/reflex", {"node": node, "check": True})[0], 503)
            self.assertEqual(self.r.post("/reflex", {"node": node, "plan": {}})[0], 503)
        self.assertEqual((start.call_count, plan.call_count), (0, 0))
        hub = RemoteThync([])
        try:
            with mock.patch.object(server, "REFLEX_HOST", "devbox1"), mock.patch.object(server, "HANDOFF", True), \
                    mock.patch.object(server, "build_graph", return_value={"nodes": [node]}), \
                    mock.patch.object(self.r, "request", side_effect=remote.RemoteError("터널 끊김")), \
                    mock.patch.object(server, "start_reflex") as start:
                status, reply = self.call(hub, {"id": node["id"], "plan": {}})
            self.assertEqual((status, start.call_count), (502, 0))
            self.assertEqual(reply["message"], "devbox1: 터널 끊김 · 시작됐는지 알 수 없어요. 맡긴 일 카드를 확인해 주세요")
            self.assertTrue(reply["unreached"])  # the page titles it "unknown", not "failed"
            with mock.patch.object(server, "REFLEX_HOST", "devbox1"), mock.patch.object(server, "HANDOFF", True), \
                    mock.patch.object(server, "build_graph", return_value={"nodes": [node]}), \
                    mock.patch.object(self.r, "post", return_value=(502, {"message": "GitHub 계정이나 PR 을 확인하지 못했어요"})):
                status, reply = self.call(hub, {"id": node["id"], "plan": {}})
            # The far end answered: nothing started there, so no "may have started", and it is named once.
            self.assertEqual((status, reply["message"]), (502, "devbox1: GitHub 계정이나 PR 을 확인하지 못했어요"))
            self.assertNotIn("unreached", reply)
        finally:
            hub.close()

    def test_a_far_end_from_before_the_check_step_is_named_and_nothing_starts_here(self):
        self.r.fetch()
        node = {"id": "pr:https://github.com/o/r/pull/3", "roles": ["review"],
                "detail": {"url": "https://github.com/o/r/pull/3", "repo": "r"}}
        hub = RemoteThync([])
        try:
            # An old thync has no FORWARDED_REFLEX path: send_error(404), an HTML body Remote.post reads as {}.
            with mock.patch.object(server, "REFLEX_HOST", "devbox1"), mock.patch.object(server, "HANDOFF", True), \
                    mock.patch.object(server, "build_graph", return_value={"nodes": [node]}), \
                    mock.patch.object(self.r, "post", return_value=(404, {})), \
                    mock.patch.object(server, "plan_reflex") as plan:
                status, reply = self.call(hub, {"id": node["id"], "check": True})
            self.assertEqual((status, plan.call_count), (404, 0))
            self.assertIn("오래된 버전", reply["message"])
        finally:
            hub.close()

    def test_forwarded_handoff_on_a_machine_with_its_own_reflex_host_is_refused(self):
        self.r.fetch()
        node = {"id": "pr:https://github.com/o/r/pull/3", "roles": ["sent"],
                "detail": {"url": "https://github.com/o/r/pull/3", "repo": "r"}}
        with mock.patch.object(server, "HANDOFF", True), mock.patch.object(server, "REFLEX_HOST", "devbox2"), \
                mock.patch.object(server, "start_reflex") as start:
            status, _ = self.r.post("/reflex", {"node": node, "check": False, "plan": {}})
        self.assertEqual((status, start.call_count), (503, 0))

    @staticmethod
    def call(hub, body):
        """POST /reflex to a thync the browser talks to (not forwarded)."""
        req = urllib.request.Request(f"http://127.0.0.1:{hub.port}/reflex", data=json.dumps(body).encode(),
                                     headers={"X-Thync-Token": "secret", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())


class ExportTest(unittest.TestCase):
    def test_only_what_the_graph_reads_goes_out(self):
        folder = Path(tempfile.mkdtemp())
        s = session_log(folder, "cccc", "/home/me/x")
        s.prompts = [(iso(9 * 3600 + i), f"old {i}") for i in range(50)] + s.prompts
        d = export.session_dict(s, time.time(), 0, time.time(), {})
        texts = [p for _, p in d["prompts"]]
        self.assertEqual(texts[0], "old 0")          # the first prompt (hand-off skill and PR)
        self.assertEqual(texts[-1], "감사 로그 고쳐줘")  # the last prompt
        self.assertNotIn("old 10", texts)             # older than the focus window
        rs = remote.RemoteSession("devbox1", json.loads(json.dumps(d)))
        self.assertEqual(rs.prompts[-1][1], "감사 로그 고쳐줘")


if __name__ == "__main__":
    unittest.main()
