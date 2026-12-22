import contextlib
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import linkding_deadlinks as ld


class Quiet(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass


class FakeSites(ThreadingHTTPServer):
    """Stands in for the linked websites. Path -> status is editable."""

    daemon_threads = True

    def __init__(self):
        self.status = {"/ok": 200, "/gone": 404, "/410": 410, "/403": 403,
                       "/429": 429, "/500": 500, "/503": 503,
                       "/401": 401, "/204": 204, "/407": 407}
        super().__init__(("127.0.0.1", 0), self.Handler)

    class Handler(Quiet):
        def do_GET(self):
            path = self.path
            if path == "/slow":
                time.sleep(1.5)
            if path == "/to-gone":
                return self.redirect("/gone")
            if path == "/to-ok":
                return self.redirect("/ok")
            if path == "/loop":
                return self.redirect("/loop")
            if path in ("/to-401", "/to-403", "/to-429"):
                return self.redirect("/" + path[4:])
            if path == "/to-ftp":
                return self.redirect("ftp://127.0.0.1/file")
            code = self.server.status.get(path, 200)
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def redirect(self, location):
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def url(self, path):
        return "http://127.0.0.1:%d%s" % (self.server_address[1], path)


class FakeLinkding(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, page_size=100):
        self.token = "secret-token"
        self.page_size = page_size
        self.bookmarks = {}  # id -> dict
        self.patches = []  # (id, body)
        self.requests = []  # every request path received
        self.fail_patch = set()
        self.broken_patch = set()
        self.next_host = None
        self.ignore_offset = False
        self.fail_listing = None  # path prefix answering 500
        self.listing_status = 200
        super().__init__(("127.0.0.1", 0), self.Handler)

    class Handler(Quiet):
        def _json(self, code, payload):
            data = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self):
            if self.headers.get("Authorization") != "Token " + self.server.token:
                self._json(401, {"detail": "bad token"})
                return False
            return True

        def do_GET(self):
            self.server.requests.append(self.path)
            if not self._authorized():
                return
            path, _, query = self.path.partition("?")
            params = dict(p.split("=") for p in query.split("&") if p)
            if self.server.listing_status != 200:
                return self._json(self.server.listing_status, {})
            if self.server.fail_listing and (
                    self.server.fail_listing == path
                    and params.get("offset", "0") != "0"):
                return self._json(500, {})
            archived = path == "/api/bookmarks/archived/"
            items = [b for b in self.server.bookmarks.values()
                     if b["is_archived"] == archived]
            offset = 0 if self.server.ignore_offset else int(params.get("offset", 0))
            size = self.server.page_size
            chunk = items[offset:offset + size]
            nxt = None
            if offset + size < len(items):
                nxt = "http://%s%s?limit=100&offset=%d" % (
                    self.server.next_host or self.headers["Host"], path, offset + size)
            self._json(200, {"count": len(items), "next": nxt,
                             "previous": None, "results": chunk})

        def do_PATCH(self):
            self.server.requests.append(self.path)
            if not self._authorized():
                return
            bid = int(self.path.strip("/").split("/")[-1])
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.server.patches.append((bid, body))
            if bid in self.server.broken_patch:
                self.send_response(200)
                self.send_header("Content-Length", "500")
                self.end_headers()
                self.wfile.write(b"{")
                self.close_connection = True
                return
            if bid in self.server.fail_patch:
                return self._json(500, {})
            self.server.bookmarks[bid]["tag_names"] = body["tag_names"]
            self._json(200, self.server.bookmarks[bid])

    def add(self, bid, url, tags, archived=False):
        self.bookmarks[bid] = {"id": bid, "url": url, "title": "t%d" % bid,
                               "tag_names": list(tags), "is_archived": archived}

    def base(self):
        return "http://127.0.0.1:%d" % self.server_address[1]


def serve(server):
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    return server


class Base(unittest.TestCase):
    def setUp(self):
        self.sites = serve(FakeSites())
        self.ld = serve(FakeLinkding())
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmp.name, "sub", "state.json")
        patcher = mock.patch.dict(os.environ, {"no_proxy": "127.0.0.1",
                                               "NO_PROXY": "127.0.0.1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        for server in (self.sites, self.ld):
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

    def run_tool(self, *args, **overrides):
        env = {"LINKDING_URL": self.ld.base(), "LINKDING_TOKEN": self.ld.token,
               "STATE_FILE": self.state_path, "CHECK_DELAY": "0",
               "CHECK_TIMEOUT": "5", "FAILS_BEFORE_TAG": "3"}
        env.update(overrides)
        env = {k: v for k, v in env.items() if v is not None}
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ld.main(list(args), env)
        return code, out.getvalue(), err.getvalue()

    def state(self):
        with open(self.state_path) as handle:
            return json.load(handle)

    def tags(self, bid):
        return self.ld.bookmarks[bid]["tag_names"]


class TaggingRules(Base):
    def test_a_tag_added_exactly_at_threshold(self):
        self.ld.add(1, self.sites.url("/gone"), ["a", "B c"])
        for _ in range(2):
            code, out, _ = self.run_tool()
            self.assertEqual(code, 0)
            self.assertEqual(self.ld.patches, [])
        self.assertEqual(self.state()["1"]["dead"], 2)
        code, out, _ = self.run_tool()
        self.assertEqual(self.ld.patches, [(1, {"tag_names": ["a", "B c", "dead"]})])
        self.assertIn("tagged 1:", out)
        self.assertIn("(404)", out)
        # already tagged: later runs send nothing more
        self.run_tool()
        self.assertEqual(len(self.ld.patches), 1)

    def test_b_tag_removed_when_link_answers(self):
        self.ld.add(1, self.sites.url("/ok"), ["x", "dead", "y"])
        code, out, _ = self.run_tool()
        self.assertEqual(self.ld.patches, [(1, {"tag_names": ["x", "y"]})])
        self.assertIn("cleared 1:", out)

    def test_b_hand_set_tag_without_state_removed_on_alive(self):
        self.ld.add(1, self.sites.url("/204"), ["dead"])
        self.run_tool()
        self.assertEqual(self.tags(1), [])

    def test_c_other_tags_untouched_and_no_needless_patch(self):
        odd = ["Zeta", "alpha", "ünï côde", "with space"]
        self.ld.add(1, self.sites.url("/gone"), odd)
        self.ld.add(2, self.sites.url("/ok"), ["keep"])
        self.ld.add(3, self.sites.url("/ok"), ["Dead", "m", "n"])
        self.ld.add(4, self.sites.url("/gone"), ["dead"])  # already tagged
        for _ in range(3):
            self.run_tool()
        self.assertEqual(self.tags(1), odd + ["dead"])
        self.assertEqual(self.tags(3), ["m", "n"])  # case-insensitive match
        self.assertEqual(self.tags(2), ["keep"])
        self.assertEqual(self.tags(4), ["dead"])
        self.assertEqual(sorted(p[0] for p in self.ld.patches), [1, 3])
        for _, body in self.ld.patches:
            self.assertEqual(list(body), ["tag_names"])
        self.ld.bookmarks[1]["url"] = self.sites.url("/ok")
        self.run_tool()
        self.assertEqual(self.tags(1), odd)

    def test_custom_dead_tag(self):
        self.ld.add(1, self.sites.url("/gone"), ["a"])
        self.run_tool(FAILS_BEFORE_TAG="1", DEAD_TAG="broken")
        self.assertEqual(self.tags(1), ["a", "broken"])

    def test_d_inconclusive_changes_nothing(self):
        paths = ["/500", "/503", "/slow"]
        for i, path in enumerate(paths, start=1):
            self.ld.add(i, self.sites.url(path), ["t"])
            self.ld.add(10 + i, self.sites.url(path), ["t", "dead"])
            self.ld.add(20 + i, self.sites.url(path), ["t", "bot-blocked"])
            self.ld.add(30 + i, self.sites.url(path), ["t", "login-wall"])
        os.makedirs(os.path.dirname(self.state_path))
        with open(self.state_path, "w") as handle:
            json.dump({str(b["id"]): {"url": b["url"], "dead": 2, "blocked": 1,
                                      "login": 1}
                       for b in self.ld.bookmarks.values()}, handle)
        code, out, _ = self.run_tool(CHECK_TIMEOUT="0.3")
        self.assertEqual(code, 0)
        self.assertEqual(self.ld.patches, [])
        for b in self.ld.bookmarks.values():
            want = ["t"] + (["dead"] if 10 < b["id"] < 20 else []) + (
                ["bot-blocked"] if 20 < b["id"] < 30 else []) + (
                ["login-wall"] if b["id"] > 30 else [])
            self.assertEqual(b["tag_names"], want, b["url"])
            entry = self.state()[str(b["id"])]
            self.assertEqual((entry["dead"], entry["blocked"], entry["login"]),
                             (2, 1, 1), b["url"])
        self.assertTrue(out.strip().endswith(
            "checked=12 dead=+0/-0 blocked=+0/-0 login=+0/-0 failing=0 "
            "inconclusive=12 skipped=0"))

    def test_d_connect_phase_timeout_changes_nothing(self):
        self.ld.add(1, self.sites.url("/ok"), ["t"])
        self.ld.add(2, self.sites.url("/ok"), ["t", "dead"])
        self.ld.add(3, self.sites.url("/ok"), ["t", "bot-blocked"])
        self.ld.add(4, self.sites.url("/ok"), ["t", "login-wall"])
        os.makedirs(os.path.dirname(self.state_path))
        with open(self.state_path, "w") as handle:
            json.dump({str(b["id"]): {"url": b["url"], "dead": 2, "blocked": 1,
                                      "login": 1}
                       for b in self.ld.bookmarks.values()}, handle)
        exc = ld.urllib.error.URLError(socket.timeout("timed out"))
        with mock.patch.object(ld.LINK_OPENER, "open", side_effect=exc):
            code, out, _ = self.run_tool()
        self.assertEqual(code, 0)
        self.assertEqual(self.ld.patches, [])
        self.assertEqual(self.tags(1), ["t"])
        self.assertEqual(self.tags(2), ["t", "dead"])
        self.assertEqual(self.tags(3), ["t", "bot-blocked"])
        self.assertEqual(self.tags(4), ["t", "login-wall"])
        for key in "1234":
            entry = self.state()[key]
            self.assertEqual((entry["dead"], entry["blocked"], entry["login"]),
                             (2, 1, 1))
        self.assertTrue(out.strip().endswith(
            "checked=4 dead=+0/-0 blocked=+0/-0 login=+0/-0 failing=0 "
            "inconclusive=4 skipped=0"))

    def test_i_blocked_tag_at_threshold_and_removed(self):
        for i, path in enumerate(["/403", "/429"], start=1):
            self.ld.add(i, self.sites.url(path), ["a", "B c"])
        for _ in range(2):
            code, out, _ = self.run_tool()
            self.assertEqual(self.ld.patches, [])
        code, out, _ = self.run_tool()
        self.assertEqual(sorted(self.ld.patches, key=lambda p: p[0]),
                         [(i, {"tag_names": ["a", "B c", "bot-blocked"]})
                          for i in (1, 2)])
        self.assertIn("tagged 1: %s bot-blocked (403)" % self.sites.url("/403"),
                      out)
        self.assertIn("tagged 2: %s bot-blocked (429)" % self.sites.url("/429"),
                      out)
        self.assertTrue(out.strip().endswith(
            "checked=2 dead=+0/-0 blocked=+2/-0 login=+0/-0 failing=0 "
            "inconclusive=0 skipped=0"))
        # already tagged: nothing more is sent, and it counts as failing
        code, out, _ = self.run_tool()
        self.assertEqual(len(self.ld.patches), 2)
        self.assertIn("blocked=+0/-0 login=+0/-0 failing=2", out)
        # first alive run removes it; first dead run removes it too
        self.sites.status["/403"] = 200
        self.sites.status["/429"] = 404
        code, out, _ = self.run_tool()
        for i in (1, 2):
            self.assertEqual(self.tags(i), ["a", "B c"])
        self.assertIn("blocked=+0/-2", out)
        self.assertEqual(self.state()["2"], {"url": self.sites.url("/429"),
                                             "dead": 1, "blocked": 0,
                                             "login": 0})

    def test_login_tag_at_threshold_never_blocked_tag(self):
        self.ld.add(1, self.sites.url("/401"), ["a", "B c"])
        for _ in range(2):
            self.run_tool()
            self.assertEqual(self.ld.patches, [])
            self.assertEqual(self.tags(1), ["a", "B c"])
        code, out, _ = self.run_tool()
        self.assertEqual(self.ld.patches,
                         [(1, {"tag_names": ["a", "B c", "login-wall"]})])
        self.assertIn("tagged 1: %s login-wall (401)" % self.sites.url("/401"),
                      out)
        self.assertTrue(out.strip().endswith(
            "checked=1 dead=+0/-0 blocked=+0/-0 login=+1/-0 failing=0 "
            "inconclusive=0 skipped=0"))
        self.run_tool()  # already tagged: nothing more, counts as failing
        self.assertEqual(len(self.ld.patches), 1)

    def test_403_and_429_never_login_tag(self):
        self.ld.add(1, self.sites.url("/403"), [])
        self.ld.add(2, self.sites.url("/429"), [])
        for _ in range(4):
            self.run_tool()
        self.assertEqual(self.tags(1), ["bot-blocked"])
        self.assertEqual(self.tags(2), ["bot-blocked"])

    def test_login_tag_removed_on_first_alive_and_first_dead_run(self):
        self.ld.add(1, self.sites.url("/ok"), ["x", "login-wall", "y"])
        self.ld.add(2, self.sites.url("/gone"), ["x", "Login-Wall"])
        self.run_tool()
        self.assertEqual(self.tags(1), ["x", "y"])
        self.assertEqual(self.tags(2), ["x"])
        self.assertEqual([p[0] for p in self.ld.patches], [1, 2])

    def test_login_tag_then_403_swaps_at_blocked_threshold(self):
        self.ld.add(1, self.sites.url("/401"), ["x"])
        for _ in range(3):
            self.run_tool()
        self.assertEqual(self.tags(1), ["x", "login-wall"])
        self.sites.status["/401"] = 403
        for _ in range(2):
            self.run_tool()
            self.assertEqual(self.tags(1), ["x", "login-wall"])
        self.assertEqual(len(self.ld.patches), 1)
        code, out, _ = self.run_tool()
        self.assertEqual(self.tags(1), ["x", "bot-blocked"])
        self.assertEqual(len(self.ld.patches), 2)
        self.assertIn("cleared 1: %s login-wall (403)" % self.sites.url("/401"),
                      out)
        self.assertIn("tagged 1: %s bot-blocked (403)" % self.sites.url("/401"),
                      out)
        self.assertTrue(out.strip().endswith(
            "checked=1 dead=+0/-0 blocked=+1/-0 login=+0/-1 failing=0 "
            "inconclusive=0 skipped=0"))

    def test_blocked_tag_then_401_swaps_at_login_threshold(self):
        self.ld.add(1, self.sites.url("/403"), ["x"])
        for _ in range(3):
            self.run_tool()
        self.assertEqual(self.tags(1), ["x", "bot-blocked"])
        self.sites.status["/403"] = 401
        for _ in range(2):
            self.run_tool()
            self.assertEqual(self.tags(1), ["x", "bot-blocked"])
        self.assertEqual(len(self.ld.patches), 1)
        self.run_tool()
        self.assertEqual(self.tags(1), ["x", "login-wall"])
        self.assertEqual(len(self.ld.patches), 2)

    def test_dead_tag_then_401_swaps_at_login_threshold(self):
        self.ld.add(1, self.sites.url("/gone"), ["x"])
        for _ in range(3):
            self.run_tool()
        self.assertEqual(self.tags(1), ["x", "dead"])
        self.sites.status["/gone"] = 401
        for _ in range(2):
            self.run_tool()
            self.assertEqual(self.tags(1), ["x", "dead"])
        self.run_tool()
        self.assertEqual(self.tags(1), ["x", "login-wall"])
        self.assertEqual(len(self.ld.patches), 2)
        self.assertEqual(self.state()["1"]["dead"], 0)

    def test_login_tag_then_dead_loses_it_at_once(self):
        self.ld.add(1, self.sites.url("/401"), ["x"])
        for _ in range(3):
            self.run_tool()
        self.assertEqual(self.tags(1), ["x", "login-wall"])
        self.sites.status["/401"] = 404
        self.run_tool()
        self.assertEqual(self.tags(1), ["x"])
        self.run_tool()
        self.assertEqual(self.tags(1), ["x"])
        self.run_tool()
        self.assertEqual(self.tags(1), ["x", "dead"])
        self.assertEqual(len(self.ld.patches), 3)

    def test_alternating_401_403_never_reaches_a_threshold(self):
        self.ld.add(1, self.sites.url("/p"), ["x"])
        for i in range(8):
            self.sites.status["/p"] = 401 if i % 2 == 0 else 403
            self.run_tool()
            self.assertEqual(self.tags(1), ["x"])
        self.assertEqual(self.ld.patches, [])
        entry = self.state()["1"]
        self.assertEqual(entry["blocked"] + entry["login"], 1)

    def test_one_patch_when_three_tags_carried_by_hand(self):
        self.ld.add(1, self.sites.url("/401"), ["dead", "k", "bot-blocked"])
        os.makedirs(os.path.dirname(self.state_path))
        with open(self.state_path, "w") as handle:
            json.dump({"1": {"url": self.sites.url("/401"), "dead": 0,
                             "blocked": 0, "login": 2}}, handle)
        self.run_tool()
        self.assertEqual(self.ld.patches,
                         [(1, {"tag_names": ["k", "login-wall"]})])

    def test_j_dead_and_blocked_never_both(self):
        self.ld.add(1, self.sites.url("/403"), ["x", "dead", "y"])
        self.ld.add(2, self.sites.url("/gone"), ["x", "bot-blocked"])
        self.run_tool()  # bookmark 2 loses the blocked tag at once
        self.assertEqual(self.tags(2), ["x"])
        self.run_tool()
        # bookmark 1 keeps dead until the blocked threshold
        self.assertEqual(self.tags(1), ["x", "dead", "y"])
        self.assertEqual([p[0] for p in self.ld.patches], [2])
        code, out, _ = self.run_tool()
        self.assertEqual(self.tags(1), ["x", "y", "bot-blocked"])
        self.assertEqual(sorted(p[0] for p in self.ld.patches), [1, 2, 2])
        self.assertEqual(self.tags(2), ["x", "dead"])
        self.assertIn("cleared 1: %s dead (403)" % self.sites.url("/403"), out)
        self.assertIn("tagged 1: %s bot-blocked (403)" % self.sites.url("/403"),
                      out)
        self.assertEqual(self.state()["1"]["dead"], 0)
        self.assertTrue(out.strip().endswith(
            "checked=2 dead=+1/-1 blocked=+1/-0 login=+0/-0 failing=0 "
            "inconclusive=0 skipped=0"))

    def test_hand_set_tags_without_state(self):
        self.ld.add(1, self.sites.url("/ok"),
                    ["dead", "bot-blocked", "login-wall", "k"])
        self.ld.add(2, self.sites.url("/403"),
                    ["dead", "bot-blocked", "login-wall"])
        self.ld.add(3, self.sites.url("/gone"),
                    ["bot-blocked", "dead", "login-wall"])
        self.ld.add(4, self.sites.url("/401"), ["login-wall", "dead"])
        self.ld.add(5, self.sites.url("/500"), ["login-wall", "dead"])
        self.run_tool()
        self.assertEqual(self.tags(1), ["k"])
        self.assertEqual(self.tags(2), ["dead", "bot-blocked", "login-wall"])
        self.assertEqual(self.tags(3), ["dead"])
        self.assertEqual(self.tags(4), ["login-wall", "dead"])
        self.assertEqual(self.tags(5), ["login-wall", "dead"])

    def test_old_state_shapes_ignored(self):
        os.makedirs(os.path.dirname(self.state_path))
        self.ld.add(1, self.sites.url("/gone"), [])
        self.ld.add(2, self.sites.url("/gone"), [])
        with open(self.state_path, "w") as handle:
            json.dump({"1": {"url": self.sites.url("/gone"), "count": 2},
                       "2": {"url": self.sites.url("/gone"), "dead": 2,
                             "blocked": 0}}, handle)
        self.run_tool()
        self.assertEqual(self.ld.patches, [])
        for key in "12":
            self.assertEqual(self.state()[key]["dead"], 1)
            self.assertEqual(self.state()[key]["login"], 0)

    def test_bad_tag_config_exits_2(self):
        self.ld.add(1, self.sites.url("/gone"), ["dead"])
        self.ld.add(2, self.sites.url("/ok"), ["login-wall"])
        for overrides in ({"DEAD_TAG": "Bot-Blocked"}, {"BLOCKED_TAG": "dead"},
                          {"DEAD_TAG": ""}, {"BLOCKED_TAG": "a b"},
                          {"DEAD_TAG": "x y"}, {"LOGIN_TAG": ""},
                          {"LOGIN_TAG": "a b"}, {"LOGIN_TAG": "DEAD"},
                          {"LOGIN_TAG": "Bot-Blocked"},
                          {"DEAD_TAG": "Login-Wall"},
                          {"BLOCKED_TAG": "login-wall"}):
            code, out, _ = self.run_tool(**overrides)
            self.assertEqual(code, 2, overrides)
            self.assertEqual(out, "", overrides)
        self.assertEqual(self.ld.requests, [])
        self.assertEqual(self.ld.patches, [])
        self.assertFalse(os.path.exists(self.state_path))
        self.assertFalse(os.path.exists(os.path.dirname(self.state_path)))

    def test_custom_login_tag(self):
        self.ld.add(1, self.sites.url("/401"), ["a"])
        self.run_tool(FAILS_BEFORE_TAG="1", LOGIN_TAG="walled")
        self.assertEqual(self.tags(1), ["a", "walled"])

    def test_custom_blocked_tag(self):
        self.ld.add(1, self.sites.url("/403"), ["a"])
        self.run_tool(FAILS_BEFORE_TAG="1", BLOCKED_TAG="walled")
        self.assertEqual(self.tags(1), ["a", "walled"])

    def test_e_archived_checked_and_tagged(self):
        self.ld.add(1, self.sites.url("/gone"), ["a"], archived=True)
        self.ld.add(2, self.sites.url("/ok"), ["dead"], archived=True)
        self.run_tool(FAILS_BEFORE_TAG="1")
        self.assertEqual(self.tags(1), ["a", "dead"])
        self.assertEqual(self.tags(2), [])

    def test_f_paging(self):
        self.ld.page_size = 2
        for i in range(1, 6):
            self.ld.add(i, self.sites.url("/ok"), [])
        for i in range(6, 10):
            self.ld.add(i, self.sites.url("/ok"), [], archived=True)
        code, out, _ = self.run_tool()
        self.assertEqual(code, 0)
        self.assertIn("checked=9 ", out)

    def test_g_dry_run(self):
        self.ld.add(1, self.sites.url("/gone"), ["a"])
        self.ld.add(2, self.sites.url("/ok"), ["dead"])
        code, out, _ = self.run_tool("--dry-run", FAILS_BEFORE_TAG="1")
        self.assertEqual(code, 0)
        self.assertEqual(self.ld.patches, [])
        self.assertFalse(os.path.exists(self.state_path))
        self.assertFalse(os.path.exists(os.path.dirname(self.state_path)))
        self.assertIn("dead=+1/-1", out)
        self.assertIn("[dry-run]", out)

    def test_h_summary_shape(self):
        self.ld.add(1, self.sites.url("/gone"), [])        # dead +1
        self.ld.add(2, self.sites.url("/410"), ["dead"])   # failing: already tagged
        self.ld.add(3, self.sites.url("/ok"), ["dead"])    # dead -1
        self.ld.add(4, self.sites.url("/ok"), [])          # alive, nothing
        self.ld.add(5, self.sites.url("/500"), [])         # inconclusive
        self.ld.add(6, "javascript:void(0)", [])           # skipped
        self.ld.add(7, self.sites.url("/403"), [])         # blocked +1
        self.ld.add(8, self.sites.url("/ok"), ["bot-blocked"])  # blocked -1
        self.ld.add(9, self.sites.url("/429"), ["bot-blocked"])  # failing
        self.ld.add(10, self.sites.url("/401"), [])        # login +1
        self.ld.add(11, self.sites.url("/ok"), ["login-wall"])  # login -1
        self.ld.add(12, self.sites.url("/401"), ["login-wall"])  # failing
        self.ld.add(13, self.sites.url("/401"), ["dead"])  # login +1, dead -1
        want = ("checked=12 dead=+1/-2 blocked=+1/-1 login=+2/-1 failing=3 "
                "inconclusive=1 skipped=1")
        code, out, _ = self.run_tool(FAILS_BEFORE_TAG="1")
        self.assertEqual(out.strip().splitlines()[-1], want)

    def test_h_summary_shape_dry_run(self):
        self.ld.add(1, self.sites.url("/gone"), [])
        self.ld.add(2, self.sites.url("/401"), ["dead"])
        self.ld.add(3, self.sites.url("/403"), ["login-wall"])
        self.ld.add(4, self.sites.url("/ok"), ["bot-blocked"])
        code, out, _ = self.run_tool("--dry-run", FAILS_BEFORE_TAG="1",
                                     BLOCKED_TAG="b", LOGIN_TAG="l")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip().splitlines()[-1],
                         "checked=4 dead=+1/-1 blocked=+1/-0 login=+1/-0 "
                         "failing=0 inconclusive=0 skipped=0")
        self.assertEqual(self.ld.patches, [])
        self.assertIn("[dry-run] tagged 2: %s l (401)" % self.sites.url("/401"),
                      out)

    def test_failing_below_threshold_counted(self):
        self.ld.add(1, self.sites.url("/gone"), [])
        code, out, _ = self.run_tool()
        self.assertTrue(out.strip().endswith(
            "checked=1 dead=+0/-0 blocked=+0/-0 login=+0/-0 failing=1 "
            "inconclusive=0 skipped=0"))


class LinkClassification(Base):
    def classify(self, url):
        return ld.check_link(url, 0.3, "ua")[0]

    def test_statuses(self):
        for path, want in [("/ok", ld.ALIVE), ("/204", ld.ALIVE),
                           ("/gone", ld.DEAD), ("/410", ld.DEAD),
                           ("/401", ld.LOGIN), ("/407", ld.INCONCLUSIVE),
                           ("/to-401", ld.LOGIN), ("/to-403", ld.BLOCKED),
                           ("/to-429", ld.BLOCKED), ("/403", ld.BLOCKED),
                           ("/429", ld.BLOCKED), ("/500", ld.INCONCLUSIVE),
                           ("/503", ld.INCONCLUSIVE), ("/slow", ld.INCONCLUSIVE),
                           ("/to-gone", ld.DEAD), ("/to-ok", ld.ALIVE),
                           ("/loop", ld.INCONCLUSIVE),
                           ("/to-ftp", ld.INCONCLUSIVE)]:
            self.assertEqual(self.classify(self.sites.url(path)), want, path)

    def test_connect_phase_timeout_is_inconclusive(self):
        exc = ld.urllib.error.URLError(socket.timeout("timed out"))
        with mock.patch.object(ld.LINK_OPENER, "open", side_effect=exc):
            self.assertEqual(ld.check_link("http://127.0.0.1:9/", 1, "ua")[0],
                             ld.INCONCLUSIVE)

    def test_connection_refused_is_dead(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        self.assertEqual(ld.check_link("http://127.0.0.1:%d/" % port, 2, "ua"),
                         (ld.DEAD, "refused"))

    def test_dns_name_not_found_is_dead_but_other_resolver_errors_are_not(self):
        real = socket.getaddrinfo

        def fake(host, *args, **kwargs):
            if host == "gone.invalid":
                raise socket.gaierror(socket.EAI_NONAME, "no such name")
            if host == "flaky.invalid":
                raise socket.gaierror(socket.EAI_AGAIN, "try again")
            return real(host, *args, **kwargs)

        with mock.patch("socket.getaddrinfo", fake):
            self.assertEqual(ld.check_link("http://gone.invalid/", 2, "ua"),
                             (ld.DEAD, "dns"))
            self.assertEqual(ld.check_link("http://flaky.invalid/", 2, "ua")[0],
                             ld.INCONCLUSIVE)

    def test_user_agent_sent(self):
        seen = []
        original = FakeSites.Handler.do_GET

        def spy(handler):
            seen.append(handler.headers["User-Agent"])
            original(handler)

        with mock.patch.object(FakeSites.Handler, "do_GET", spy):
            ld.check_link(self.sites.url("/ok"), 2, "my-agent")
        self.assertEqual(seen, ["my-agent"])


class EdgeCases(Base):
    def test_non_http_urls_skipped_and_never_touched(self):
        urls = ["javascript:alert(1)", "file:///etc/hostname", "chrome://x",
                "mailto:a@b.c", "about:blank", "ftp://127.0.0.1/f", "http://",
                "http://[bad"]
        for i, url in enumerate(urls, start=1):
            self.ld.add(i, url, ["dead", "k"])
        code, out, _ = self.run_tool(FAILS_BEFORE_TAG="1")
        self.assertEqual(self.ld.patches, [])
        self.assertIn("checked=0 dead=+0/-0 blocked=+0/-0 login=+0/-0 "
                      "failing=0 inconclusive=0 skipped=%d" % len(urls), out)

    def test_unparseable_ports_skipped(self):
        for i, url in enumerate(["http://h:abc/", "http://127.0.0.1:99999/"],
                                start=1):
            self.ld.add(i, url, ["dead", "k"])
        code, out, _ = self.run_tool(FAILS_BEFORE_TAG="1")
        self.assertEqual(self.ld.patches, [])
        self.assertIn("checked=0 dead=+0/-0 blocked=+0/-0 login=+0/-0 "
                      "failing=0 inconclusive=0 skipped=2", out)

    def test_next_url_from_response_never_requested(self):
        hits = []

        class Spy(Quiet):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()

        other = serve(ThreadingHTTPServer(("127.0.0.1", 0), Spy))
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        self.ld.next_host = "127.0.0.1:%d" % other.server_address[1]
        self.ld.page_size = 2
        for i in range(1, 6):
            self.ld.add(i, self.sites.url("/ok"), [])
        code, out, _ = self.run_tool()
        self.assertEqual(code, 0)
        self.assertEqual(hits, [])
        self.assertIn("checked=5 ", out)

    def test_server_ignoring_offset_is_a_failed_listing(self):
        self.ld.page_size = 2
        self.ld.ignore_offset = True
        for i in range(1, 6):
            self.ld.add(i, self.sites.url("/gone"), [])
        code, out, err = self.run_tool(FAILS_BEFORE_TAG="1")
        self.assertNotEqual(code, 0)
        self.assertIn("no new bookmark", err)
        self.assertEqual(self.ld.patches, [])
        self.assertFalse(os.path.exists(self.state_path))
        self.assertNotIn("checked=", out)

    def test_seen_ids_are_per_listing(self):
        # same id in both listings must not make the archived page look stale
        ITEM = {"id": 1, "url": "http://x/", "tag_names": []}
        pages = {"/api/bookmarks/": {"results": [ITEM], "next": None},
                 "/api/bookmarks/archived/": {"results": [ITEM],
                                              "next": "x"}}
        calls = []

        def fake(token, url):
            calls.append(url)
            path = url.split("?")[0][len("http://l"):]
            page = dict(pages[path])
            if path.endswith("archived/") and len(calls) > 2:
                page = {"results": [], "next": None}
            return page

        with mock.patch.object(ld, "_api_request", side_effect=fake):
            self.assertEqual(len(ld.list_bookmarks("http://l", "t")), 1)

    def test_empty_page_with_next_is_a_failed_listing(self):
        with mock.patch.object(ld, "_api_request", return_value={
                "results": [], "next": "http://x/"}) as fake:
            with self.assertRaises(ld.ApiError):
                ld.list_bookmarks("http://l", "t")
        self.assertEqual(fake.call_count, 1)  # no loop

    def test_empty_instance_is_a_clean_run(self):
        code, out, err = self.run_tool()
        self.assertEqual(code, 0)
        self.assertTrue(out.strip().endswith(
            "checked=0 dead=+0/-0 blocked=+0/-0 login=+0/-0 failing=0 "
            "inconclusive=0 skipped=0"))

    def test_malformed_listing_is_a_failed_listing(self):
        self.ld.add(1, self.sites.url("/gone"), [])
        bad_pages = [
            {"results": [{"url": "http://x/", "tag_names": []}], "next": None},
            {"results": ["text"], "next": None},
            {"results": [{"id": 1, "url": "http://x/"}], "next": None},
            {"results": [{"id": 1, "url": None, "tag_names": []}], "next": None},
            {"next": None},
            ["not", "an", "object"],
        ]
        for page in bad_pages:
            with mock.patch.object(ld, "_api_request", return_value=page):
                code, out, err = self.run_tool(FAILS_BEFORE_TAG="1")
            self.assertEqual(code, 1, page)
            self.assertIn("unexpected response", err)
            self.assertNotIn("Traceback", err)
            self.assertEqual(self.ld.patches, [])
            self.assertFalse(os.path.exists(self.state_path))

    def test_broken_patch_response_is_a_failed_patch(self):
        self.ld.add(1, self.sites.url("/gone"), ["a"])
        self.ld.add(2, self.sites.url("/gone"), ["b"])
        self.ld.broken_patch = {1}
        code, out, err = self.run_tool(FAILS_BEFORE_TAG="1")
        self.assertEqual(code, 1)
        self.assertIn("bookmark 1", err)
        self.assertEqual(self.tags(2), ["b", "dead"])
        self.assertIn("dead=+1/-0 ", out)
        self.assertNotIn("1", self.state())

    def test_ctrl_c_writes_no_state(self):
        self.ld.add(1, self.sites.url("/ok"), [])
        with mock.patch.object(ld, "check_link", side_effect=KeyboardInterrupt):
            code, _, _ = self.run_tool()
        self.assertEqual(code, 130)
        self.assertFalse(os.path.exists(self.state_path))
        self.assertEqual(self.ld.patches, [])

    def test_linkding_403_changes_nothing(self):
        self.ld.add(1, self.sites.url("/gone"), [])
        self.ld.listing_status = 403
        code, _, err = self.run_tool(FAILS_BEFORE_TAG="1")
        self.assertNotEqual(code, 0)
        self.assertIn("403", err)
        self.assertEqual(self.ld.patches, [])
        self.assertFalse(os.path.exists(self.state_path))

    def test_url_change_resets_count(self):
        self.ld.add(1, self.sites.url("/gone"), [])
        self.run_tool()
        self.run_tool()
        self.assertEqual(self.state()["1"]["dead"], 2)
        self.ld.bookmarks[1]["url"] = self.sites.url("/410")
        self.run_tool()
        self.assertEqual(self.ld.patches, [])
        self.assertEqual(self.state()["1"]["dead"], 1)

    def test_url_change_resets_all_three_counts(self):
        os.makedirs(os.path.dirname(self.state_path))
        self.ld.add(1, self.sites.url("/401"), ["x"])
        with open(self.state_path, "w") as handle:
            json.dump({"1": {"url": self.sites.url("/old"), "dead": 2,
                             "blocked": 2, "login": 2}}, handle)
        self.run_tool()
        self.assertEqual(self.ld.patches, [])
        self.assertEqual(self.state()["1"], {"url": self.sites.url("/401"),
                                             "dead": 0, "blocked": 0,
                                             "login": 1})

    def test_hand_tagged_dead_link_keeps_tag_and_counts(self):
        self.ld.add(1, self.sites.url("/gone"), ["dead"])
        self.run_tool()
        self.assertEqual(self.state()["1"]["dead"], 1)
        self.assertEqual(self.ld.patches, [])

    def test_removed_bookmarks_dropped_from_state(self):
        self.ld.add(1, self.sites.url("/ok"), [])
        self.ld.add(2, self.sites.url("/ok"), [])
        self.run_tool()
        del self.ld.bookmarks[2]
        self.run_tool()
        self.assertEqual(list(self.state()), ["1"])

    def test_same_url_twice_checked_twice(self):
        self.ld.add(1, self.sites.url("/ok"), [])
        self.ld.add(2, self.sites.url("/ok"), [])
        _, out, _ = self.run_tool()
        self.assertIn("checked=2 ", out)

    def test_corrupt_state_warns_and_starts_empty(self):
        os.makedirs(os.path.dirname(self.state_path))
        with open(self.state_path, "w") as handle:
            handle.write("{not json")
        self.ld.add(1, self.sites.url("/ok"), ["dead"])
        code, out, err = self.run_tool()
        self.assertEqual(code, 0)
        self.assertIn("warning", err)
        self.assertEqual(self.state()["1"]["dead"], 0)

    def test_state_written_atomically_without_leftovers(self):
        self.ld.add(1, self.sites.url("/ok"), [])
        self.run_tool()
        self.assertEqual(os.listdir(os.path.dirname(self.state_path)),
                         ["state.json"])

    def test_listing_failure_changes_nothing(self):
        self.ld.page_size = 1
        self.ld.add(1, self.sites.url("/gone"), [])
        self.ld.add(2, self.sites.url("/gone"), [])
        self.ld.fail_listing = "/api/bookmarks/"  # second page fails
        code, out, err = self.run_tool(FAILS_BEFORE_TAG="1")
        self.assertEqual(code, 1)
        self.assertEqual(self.ld.patches, [])
        self.assertFalse(os.path.exists(self.state_path))
        self.assertNotIn("checked=", out)
        self.assertNotIn(self.ld.token, err)

    def test_linkding_auth_error_exits_nonzero(self):
        self.ld.add(1, self.sites.url("/gone"), [])
        code, out, err = self.run_tool(LINKDING_TOKEN="wrong")
        self.assertEqual(code, 1)
        self.assertIn("401", err)
        self.assertNotIn("wrong", err)
        self.assertFalse(os.path.exists(self.state_path))

    def test_linkding_unreachable(self):
        code, _, err = self.run_tool(LINKDING_URL="http://127.0.0.1:1")
        self.assertEqual(code, 1)
        self.assertTrue(err)

    def test_failed_patch_keeps_old_state_and_continues(self):
        self.ld.add(1, self.sites.url("/gone"), ["a"])
        self.ld.add(2, self.sites.url("/gone"), ["b"])
        self.ld.fail_patch = {1}
        self.run_tool(FAILS_BEFORE_TAG="2")
        code, out, err = self.run_tool(FAILS_BEFORE_TAG="2")
        self.assertEqual(code, 1)
        self.assertIn("bookmark 1", err)
        self.assertEqual(self.tags(2), ["b", "dead"])
        self.assertIn("dead=+1/-0 ", out)
        self.assertEqual(self.state()["1"]["dead"], 1)  # old entry kept
        self.ld.fail_patch = set()
        code, out, _ = self.run_tool(FAILS_BEFORE_TAG="2")
        self.assertEqual(code, 0)
        self.assertEqual(self.tags(1), ["a", "dead"])

    def test_failed_patch_on_login_and_blocked_changes(self):
        # 1: login tag added; 2: blocked tag added; 3: login -> blocked swap;
        # 4: succeeds and is the only one counted
        self.ld.add(1, self.sites.url("/401"), ["a"])
        self.ld.add(2, self.sites.url("/403"), ["b"])
        self.ld.add(3, self.sites.url("/403"), ["c", "login-wall"])
        self.ld.add(4, self.sites.url("/401"), ["d"])
        self.ld.fail_patch = {1, 2, 3}
        self.run_tool(FAILS_BEFORE_TAG="2")
        before = self.state()
        code, out, err = self.run_tool(FAILS_BEFORE_TAG="2")
        self.assertEqual(code, 1)
        for bid in "123":
            self.assertIn("bookmark %s" % bid, err)
        self.assertEqual(self.tags(4), ["d", "login-wall"])
        self.assertTrue(out.strip().endswith(
            "checked=4 dead=+0/-0 blocked=+0/-0 login=+1/-0 failing=0 "
            "inconclusive=0 skipped=0"))
        for bid in "123":
            self.assertEqual(self.state()[bid], before[bid])  # old entry kept
        self.assertEqual(self.state()["1"]["login"], 1)
        self.assertEqual(self.state()["2"]["blocked"], 1)
        self.ld.fail_patch = set()
        code, _, _ = self.run_tool(FAILS_BEFORE_TAG="2")
        self.assertEqual(code, 0)
        self.assertEqual(self.tags(1), ["a", "login-wall"])
        self.assertEqual(self.tags(2), ["b", "bot-blocked"])
        self.assertEqual(self.tags(3), ["c", "bot-blocked"])

    def test_config_errors_exit_2_and_contact_nothing(self):
        self.ld.add(1, self.sites.url("/gone"), [])
        for overrides in ({"LINKDING_URL": None}, {"LINKDING_TOKEN": None},
                          {"FAILS_BEFORE_TAG": "0"}, {"FAILS_BEFORE_TAG": "x"},
                          {"CHECK_DELAY": "-1"}, {"LINKDING_URL": "ftp://h"},
                          {"CHECK_DELAY": "inf"}, {"CHECK_DELAY": "nan"},
                          {"CHECK_TIMEOUT": "inf"}, {"CHECK_TIMEOUT": "nan"},
                          {"CHECK_TIMEOUT": "0"}, {"CHECK_TIMEOUT": "-5"},
                          {"FAILS_BEFORE_TAG": "1.5"},
                          {"FAILS_BEFORE_TAG": "inf"}):
            code, out, err = self.run_tool(**overrides)
            self.assertEqual(code, 2, overrides)
            self.assertEqual(out, "")
        self.assertEqual(self.ld.patches, [])
        self.assertFalse(os.path.exists(self.state_path))

    def test_trailing_slash_in_url(self):
        self.ld.add(1, self.sites.url("/ok"), [])
        code, out, _ = self.run_tool(LINKDING_URL=self.ld.base() + "/")
        self.assertEqual(code, 0)
        self.assertIn("checked=1 ", out)

    def test_token_never_printed(self):
        self.ld.add(1, self.sites.url("/gone"), [])
        _, out, err = self.run_tool(FAILS_BEFORE_TAG="1")
        self.assertNotIn(self.ld.token, out + err)


if __name__ == "__main__":
    unittest.main()
