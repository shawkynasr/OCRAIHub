"""Regression tests: retries that keep the remote job, safe figure handling, download limits,
TextIn file names, native-PDF page range. Run: python tests/test_network_and_figures.py
No network is used: requests.get/post/put are replaced by scripted fakes and a fake clock."""
import io, json, os, sys, tempfile, types, zipfile
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import requests
import pymupdf
from PySide6.QtWidgets import QApplication

import OCRAIHub as app_mod
from test_regressions import make_images, make_worker

_app = QApplication.instance() or QApplication([])


class FakeResp:
    def __init__(self, status=200, body=None, content=b"", ctype="application/json", length=None):
        self.status_code = status
        self._body = body
        self.content = content if content else (json.dumps(body).encode() if body is not None else b"")
        self.text = self.content.decode("utf-8", "ignore")
        self.headers = {"Content-Type": ctype}
        if length is not None:
            self.headers["Content-Length"] = str(length)

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)

    def iter_content(self, n):
        for i in range(0, len(self.content), n):
            yield self.content[i:i + n]

    def close(self):
        pass


class Net:
    """Scripted requests.post / get / put. The last item of a script repeats forever."""
    def __init__(self, post=(), get=(), put=()):
        self.scripts = {"post": list(post), "get": list(get), "put": list(put)}
        self.calls = {"post": [], "get": [], "put": []}
        self.kwargs = {"post": [], "get": [], "put": []}

    def _make(self, kind):
        def call(url, **kw):
            self.calls[kind].append(url); self.kwargs[kind].append(kw)
            sc = self.scripts[kind]
            item = sc.pop(0) if len(sc) > 1 else sc[0]
            if isinstance(item, Exception):
                raise item
            return item
        return call

    @property
    def posts(self): return self.calls["post"]
    @property
    def gets(self): return self.calls["get"]
    @property
    def puts(self): return self.calls["put"]

    def __enter__(self):
        self._old = (requests.post, requests.get, requests.put)
        requests.post, requests.get, requests.put = self._make("post"), self._make("get"), self._make("put")
        return self

    def __exit__(self, *a):
        requests.post, requests.get, requests.put = self._old


class Clock:
    def __init__(self): self.t = 0.0
    def now(self): return self.t
    def sleep(self, s): self.t += s


def provider_worker(images=(), engine="Baidu PaddleOCR-VL", **kw):
    w = app_mod.RequestWorker("tok", "m", "p", list(images), [], delay_seconds=0, engine=engine, **kw)
    w.clock = Clock()
    w._clock, w.sleep_with_check = w.clock.now, w.clock.sleep
    w.events = {"status": [], "issues": [], "outcome": [], "error": []}
    w.status_update.connect(w.events["status"].append)
    w.issues_report.connect(w.events["issues"].append)
    w.outcome.connect(w.events["outcome"].append)
    w.error.connect(w.events["error"].append)
    return w


baidu_worker = provider_worker
JOB_OK = FakeResp(200, {"data": {"jobId": "J1"}})
RUNNING = FakeResp(200, {"data": {"jobId": "J1", "state": "running", "extractProgress": {"totalPages": 5, "extractedPages": 1}}})
DONE = FakeResp(200, {"data": {"jobId": "J1", "state": "done", "resultUrl": {"jsonUrl": "http://x/result.jsonl"},
                               "extractProgress": {"extractedPages": 1}}})
LINE = json.dumps({"result": {"layoutParsingResults": [{"markdown": {"text": "HELLO"}}]}})
RESULT = FakeResp(200, content=LINE.encode(), ctype="application/jsonl")


def one_image_run(worker_factory, net):
    with tempfile.TemporaryDirectory() as d:
        w = worker_factory(make_images(d, 1))
        with net:
            w.run()
        return w


# ------------------------------------------------------------------------------ Baidu
def test_poll_hiccups_do_not_reupload():
    w = baidu_worker()
    net = Net([JOB_OK], [requests.ConnectionError("x"), requests.Timeout("y"), DONE, RESULT])
    with net:
        assert w.process_baidu_async(b"data", "a.jpg", "base") == "HELLO"
    assert len(net.posts) == 1


def test_lost_contact_while_polling_stops_without_resubmitting():
    w = baidu_worker()
    net = Net([JOB_OK], [requests.ConnectionError("down")])
    with net:
        try:
            w.process_baidu_async(b"data", "a.jpg", "base"); raise AssertionError("expected NoRetryError")
        except app_mod.NoRetryError as e:
            assert e.job_id == "J1" and e.remote_may_continue
    assert len(net.posts) == 1


def test_polling_expiry_does_not_resubmit_the_batch():
    net = Net([JOB_OK], [RUNNING])
    w = one_image_run(baidu_worker, net)
    assert len(net.posts) == 1, f"submitted {len(net.posts)} times"
    assert w.events["outcome"] == ["completed_with_issues"]
    issue = w.events["issues"][0][0]
    assert "J1" in issue and "may still finish" in issue and "scan0.png" in issue


def test_malformed_result_after_acceptance_does_not_resubmit():
    net = Net([JOB_OK], [DONE, FakeResp(200, content=b"not json at all", ctype="text/plain")])
    w = one_image_run(baidu_worker, net)
    assert len(net.posts) == 1 and w.events["outcome"] == ["completed_with_issues"]


def test_provider_reported_failure_is_reported_not_retried():
    failed = FakeResp(200, {"data": {"jobId": "J1", "state": "failed", "errorMsg": "unsupported format"}})
    net = Net([JOB_OK], [failed])
    w = one_image_run(baidu_worker, net)
    assert len(net.posts) == 1
    issue = w.events["issues"][0][0]
    assert "unsupported format" not in issue and "reported the job failed" in issue and "no provider job is still running" in issue


def test_rejected_credentials_are_reported_immediately():
    net = Net([FakeResp(401, content=b"bad token", ctype="text/plain")], [])
    w = one_image_run(baidu_worker, net)
    assert len(net.posts) == 1 and "HTTP 401" in w.events["issues"][0][0]


def test_server_error_on_submit_is_uncertain_and_not_resubmitted():
    # a gateway can fail after the service behind it accepted the job: a POST is not idempotent
    for code in (500, 502, 503, 504):
        net = Net([FakeResp(code, content=b"bad gateway", ctype="text/plain")], [])
        w = one_image_run(baidu_worker, net)
        assert len(net.posts) == 1, f"HTTP {code}: {len(net.posts)} submissions"
        assert "may have been accepted" in w.events["issues"][0][0] and "dashboard" in w.events["issues"][0][0]


def test_rate_limit_and_connect_timeout_are_retried_a_bounded_number_of_times():
    # 429 = refused, connect timeout = nothing was sent: neither can have created a job
    for first in (FakeResp(429, content=b"slow down", ctype="text/plain"), requests.ConnectTimeout("no route")):
        net = Net([first], [])
        w = one_image_run(baidu_worker, net)
        assert len(net.posts) == 3, type(first).__name__          # 1 + MAX_RETRIES


def test_200_without_job_id_or_with_error_code_is_not_resubmitted():
    cases = [FakeResp(200, {"code": 0, "data": {}}),
             FakeResp(200, {"code": 500, "msg": "internal"}),
             FakeResp(200, {"data": None})]
    for resp in cases:
        net = Net([resp], [])
        w = one_image_run(baidu_worker, net)
        assert len(net.posts) == 1, f"{resp.text}: {len(net.posts)} submissions"
        assert w.events["outcome"] == ["completed_with_issues"]


def test_malformed_submission_responses_are_uncertain_and_not_resubmitted():
    bad = [FakeResp(200, {"code": 0, "data": {"jobId": None}}),          # null id
           FakeResp(200, {"data": {"jobId": ""}}),                         # empty id
           FakeResp(200, {"data": {"jobId": "   "}}),                      # blank id
           FakeResp(200, {"data": {"jobId": 123}}),                        # wrong type
           FakeResp(200, {"data": {"jobId": ["x"]}}),
           FakeResp(200, {"data": "oops"}),                                # data is not an object
           FakeResp(200, {"data": None}),
           FakeResp(200, [])]                                              # a JSON array, not an object
    for resp in bad:
        net = Net([resp], [])
        w = one_image_run(baidu_worker, net)
        assert len(net.posts) == 1, f"{resp.text}: {len(net.posts)} submissions"
        assert w.events["outcome"] == ["completed_with_issues"]
        assert "dashboard" in w.events["issues"][0][0]


def test_malformed_mineru_creation_responses_never_upload():
    for resp in (FakeResp(200, []), FakeResp(200, {"code": 0, "data": {"batch_id": 5, "file_urls": ["u"]}}),
                 FakeResp(200, {"code": 0, "data": None})):
        net = Net([resp], [], [FakeResp(200)])
        one_image_run(lambda imgs: provider_worker(imgs, engine="MinerU"), net)
        assert net.puts == [], resp.text           # nothing was ever uploaded (retrying creation is harmless)


def test_queue_full_10010_waits_and_asks_again():
    w = baidu_worker()
    net = Net([FakeResp(200, {"code": 10010, "msg": "queue full"}), JOB_OK], [DONE, RESULT])
    with net:
        assert w.process_baidu_async(b"data", "a.jpg", "base") == "HELLO"
    assert len(net.posts) == 2


def test_ambiguous_submit_timeout_is_not_retried_and_item_is_skipped():
    with tempfile.TemporaryDirectory() as d:
        w = baidu_worker(make_images(d, 2))
        net = Net([requests.Timeout("no answer")], [])
        with net:
            w.run()
        assert len(net.posts) == 2, "one attempt per item, never a resubmission of the same item"
        assert w.events["outcome"] == ["completed_with_issues"]
        assert "skipped" in w.events["issues"][0][0] and "scan0.png" in w.events["issues"][0][0]
        assert "scan1.png" in w.events["issues"][0][1]


def test_result_download_retries_same_url_without_resubmitting():
    w = baidu_worker()
    net = Net([JOB_OK], [DONE, requests.ConnectionError("blip"), RESULT])
    with net:
        assert w.process_baidu_async(b"data", "a.jpg", "base") == "HELLO"
    assert len(net.posts) == 1 and net.gets.count("http://x/result.jsonl") == 2


def test_each_poll_request_is_limited_to_the_time_left():
    w = baidu_worker(); w.POLL_DEADLINE_S = 12
    net = Net([JOB_OK], [RUNNING])
    with net:
        try:
            w.process_baidu_async(b"data", "a.jpg", "base")
        except app_mod.NoRetryError:
            pass
    last = net.kwargs["get"][-1]["timeout"]
    assert max(last) <= 12 and w.clock.t <= 12 + 5


# ------------------------------------------------------------------------------ download limits
def test_download_is_stopped_at_the_size_limit():
    w = baidu_worker()
    big = FakeResp(200, content=b"x" * 5000, ctype="application/octet-stream")
    with Net([], [big]):
        try:
            w._get_with_retries("http://x", "file", max_bytes=1000); raise AssertionError("expected NoRetryError")
        except app_mod.NoRetryError as e:
            assert "larger" in str(e)
    declared = FakeResp(200, content=b"x", length=10 ** 9)
    with Net([], [declared]):
        try:
            w._get_with_retries("http://x", "file", max_bytes=1000); raise AssertionError("expected NoRetryError")
        except app_mod.NoRetryError as e:
            assert "too large" in str(e)


# ------------------------------------------------------------------------------ figures
def test_figure_names_cannot_escape_and_error_pages_are_not_saved():
    with tempfile.TemporaryDirectory() as root:
        out = os.path.join(root, "out"); os.makedirs(out)
        base = os.path.join(out, "book")
        w = baidu_worker()
        names = {"imgs/ok.jpg": "u1", "../../evil.jpg": "u2", "/abs_evil.jpg": "u3",
                 "C:\\win\\evil2.jpg": "u4", "a/../../evil3.jpg": "u5", "imgs/expired.jpg": "u6", "imgs/page.jpg": "u7"}
        table = {"u1": FakeResp(200, content=b"JPG1", ctype="image/jpeg"),
                 "u2": FakeResp(200, content=b"2", ctype="image/jpeg"),
                 "u3": FakeResp(200, content=b"3", ctype="image/jpeg"),
                 "u4": FakeResp(200, content=b"4", ctype="image/jpeg"),
                 "u5": FakeResp(200, content=b"5", ctype="image/jpeg"),
                 "u6": FakeResp(403, content=b"<Error>expired</Error>", ctype="application/xml"),
                 "u7": FakeResp(200, content=b"<html>denied</html>", ctype="text/html")}
        old = requests.get
        requests.get = lambda url, **kw: table[url]
        try:
            mapping = w.download_extracted_images(names, base)
        finally:
            requests.get = old
        assert sorted(os.listdir(root)) == ["out"], "nothing may be written outside the output folder"
        saved = [os.path.relpath(os.path.join(r, f), base + "_images").replace(os.sep, "/")
                 for r, _, fs in os.walk(base + "_images") for f in fs]
        assert "imgs/ok.jpg" in saved and not any("expired" in p or "page.jpg" in p for p in saved), saved
        assert "imgs/expired.jpg" not in mapping and "imgs/page.jpg" not in mapping


def test_symlinks_are_never_followed():
    for use_dir_fd in (True, False):
        with tempfile.TemporaryDirectory() as root:
            outside = os.path.join(root, "outside"); os.makedirs(outside)
            folder = os.path.join(root, "out", "book_images"); os.makedirs(folder)
            os.symlink(outside, os.path.join(folder, "imgs"))                       # symlinked sub-directory
            os.symlink(os.path.join(outside, "target.jpg"), os.path.join(folder, "leak.jpg"))   # symlinked file
            w = baidu_worker()
            old = app_mod._USE_DIR_FD
            app_mod._USE_DIR_FD = use_dir_fd and old
            try:
                assert w._save_figure(folder, "imgs/pwn.jpg", b"X") is None
                # a symlinked file is never written through: refused, or saved under a new name
                assert w._save_figure(folder, "leak.jpg", b"X") in (None, "leak_2.jpg")
                assert w._save_figure(folder, "fine.jpg", b"X") == "fine.jpg"
            finally:
                app_mod._USE_DIR_FD = old
            assert os.listdir(outside) == [], f"a file was written through a symlink (dir_fd={use_dir_fd})"


def test_same_name_different_content_is_never_overwritten():
    with tempfile.TemporaryDirectory() as root:
        w = baidu_worker()
        assert w._save_figure(root, "a/x.jpg", b"ONE") == "a/x.jpg"
        assert w._save_figure(root, "a/x.jpg", b"ONE") == "a/x.jpg"       # identical: reused
        assert w._save_figure(root, "a/x.jpg", b"TWO") == "a/x_2.jpg"
        assert open(os.path.join(root, "a", "x.jpg"), "rb").read() == b"ONE"


def test_link_rewriting_changes_only_image_destinations():
    rw = app_mod.rewrite_figure_links
    m = {"a.png": "a.png"}
    out = rw("The file a.png is mentioned. ![figure](a.png)", m, "b_images")
    assert out == "The file a.png is mentioned. ![figure](b_images/a.png)", out
    # code stays exactly as written
    md = "Use `![x](a.png)` here.\n\n```\n![x](a.png)\n<img src=\"a.png\">\n```\n\n![y](a.png)"
    out = rw(md, m, "b_images")
    assert out.count("b_images/a.png") == 1 and out.endswith("![y](b_images/a.png)")
    assert "`![x](a.png)`" in out and "<img src=\"a.png\">" in out
    # title, angle brackets, spaces, parentheses, escaped parentheses
    out = rw('![t](a.png "Title a.png")', m, "b_images")
    assert out == '![t](b_images/a.png "Title a.png")', out
    out = rw("![s](<my pic.png>)", {"my pic.png": "my pic.png"}, "b images")
    assert out == "![s](b%20images/my%20pic.png)", out
    out = rw("![p](a(1).png) and ![q](b\\(2\\).png)", {"a(1).png": "a(1).png", "b(2).png": "b(2).png"}, "f")
    assert "![p](f/a%281%29.png)" in out and "![q](f/b%282%29.png)" in out, out
    # reference style: only definitions that an image uses
    md = "![fig][one] and [a link][two]\n\n[one]: a.png \"T\"\n[two]: a.png\n"
    out = rw(md, m, "f")
    assert '[one]: f/a.png "T"' in out and "[two]: a.png" in out, out
    # HTML: only src changes
    out = rw("<img alt=\"a.png\" src='a.png' width=\"3\"> text a.png", m, "f")
    assert out == "<img alt=\"a.png\" src='f/a.png' width=\"3\"> text a.png", out
    # names that are not figures are untouched
    assert rw("![z](other.png)", m, "f") == "![z](other.png)"


def test_link_rewriting_exact_reviewer_cases():
    rw = app_mod.rewrite_figure_links
    m = {"a.png": "a.png"}
    assert rw('<img data-src="a.png" src="a.png">', m, "f") == '<img data-src="a.png" src="f/a.png">'
    assert rw("<img alt=\"src='a.png'\" src=\"a.png\">", m, "f") == "<img alt=\"src='a.png'\" src=\"f/a.png\">"
    assert rw("![figure][]\n\n[figure]: a.png\n", m, "f") == "![figure][]\n\n[figure]: f/a.png\n"
    assert rw("![alt text][]\n\n[Alt   Text]: a.png\n", m, "f").endswith("[Alt   Text]: f/a.png\n")


# ---- deadlines ------------------------------------------------------------------------------------------
def test_no_poll_request_is_started_at_or_after_the_deadline():
    w = baidu_worker(); w.POLL_DEADLINE_S = 10
    st = w._new_poll_clock(); w.clock.t = 10.0                       # exactly at expiry
    net = Net([], [RUNNING])
    with net:
        try:
            w._poll_request("http://p", {}, st, "Baidu", "J1", lambda p: True); raise AssertionError("expected NoRetryError")
        except app_mod.NoRetryError as e:
            assert "did not finish" in str(e)
    assert net.gets == []


def test_poll_request_timeouts_fit_inside_the_stall_window():
    w = baidu_worker(); st = w._new_poll_clock(); w.clock.t = 85.0   # 5 s before the 90 s limit
    net = Net([], [RUNNING])
    with net:
        w._poll_request("http://p", {}, st, "Baidu", "J1", lambda p: False)
    assert max(net.kwargs["get"][0]["timeout"]) <= 5.0
    w.clock.t = 90.0
    with Net([], [RUNNING]) as net2:
        try:
            w._poll_request("http://p", {}, st, "Baidu", "J1", lambda p: False); raise AssertionError("expected NoRetryError")
        except app_mod.NoRetryError as e:
            assert "Lost contact" in str(e)
    assert net2.gets == []


def test_one_download_deadline_covers_all_retries():
    w = baidu_worker()
    with Net([], [requests.ConnectionError("down")]):
        try:
            w._get_with_retries("http://x", "file", tries=50, max_seconds=10)
            raise AssertionError("expected NoRetryError")
        except app_mod.NoRetryError as e:
            assert "within 10 s" in str(e)
    assert w.clock.t <= 10 + 2 * 50          # sleeps stop once the deadline passed, not after 50 attempts
    assert w.clock.t < 40


# ------------------------------------------------------------------------------ MinerU
def make_zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for k, v in files.items():
            z.writestr(k, v)
    return buf.getvalue()


BATCH_OK = FakeResp(200, {"code": 0, "data": {"batch_id": "B1", "file_urls": ["http://up/1"]}})
ZIP_OK = FakeResp(200, content=make_zip({"full.md": "HELLO"}), ctype="application/zip")


def mineru_state(state, **extra):
    row = {"file_name": "x", "state": state, **extra}
    return FakeResp(200, {"code": 0, "data": {"batch_id": "B1", "extract_result": [row]}})


MINERU_DONE = mineru_state("done", full_zip_url="http://z/1")


def mineru_run(post, get, put):
    return one_image_run(lambda imgs: provider_worker(imgs, engine="MinerU"), Net(post, get, put))


def test_mineru_polling_error_expiry_and_failure_never_create_a_second_batch():
    for get in ([FakeResp(200, {"code": 7, "msg": "boom"})],          # never a valid answer -> stall
                [mineru_state("running")],                             # never finishes -> deadline
                [mineru_state("failed", err_msg="bad page")]):          # provider says failed
        net = Net([BATCH_OK], get, [FakeResp(200)])
        w = one_image_run(lambda imgs: provider_worker(imgs, engine="MinerU"), net)
        assert len(net.posts) == 1, f"{len(net.posts)} batches for {get[0].text[:40]}"
        assert w.events["outcome"] == ["completed_with_issues"] and "B1" in w.events["issues"][0][0]
    assert "reported a failure" in w.events["issues"][0][0] and "bad page" not in w.events["issues"][0][0]


def test_mineru_corrupt_zip_after_completion_does_not_resubmit():
    net = Net([BATCH_OK], [MINERU_DONE, FakeResp(200, content=b"PK-not-a-zip", ctype="application/zip")], [FakeResp(200)])
    w = one_image_run(lambda imgs: provider_worker(imgs, engine="MinerU"), net)
    assert len(net.posts) == 1 and "could not be read" in w.events["issues"][0][0]


def test_mineru_upload_timeout_but_server_has_the_file_continues_same_batch():
    net = Net([BATCH_OK], [mineru_state("pending"), MINERU_DONE, ZIP_OK], [requests.Timeout("slow")])
    w = one_image_run(lambda imgs: provider_worker(imgs, engine="MinerU"), net)
    assert len(net.posts) == 1 and len(net.puts) == 1
    assert w.events["outcome"] == ["completed"]


def test_mineru_upload_not_received_resends_to_the_same_presigned_url():
    net = Net([BATCH_OK], [mineru_state("waiting-file"), MINERU_DONE, ZIP_OK], [requests.Timeout("slow"), FakeResp(200)])
    w = one_image_run(lambda imgs: provider_worker(imgs, engine="MinerU"), net)
    assert len(net.posts) == 1 and net.puts == ["http://up/1", "http://up/1"]
    assert w.events["outcome"] == ["completed"]


def test_mineru_upload_with_unknown_state_is_left_uncertain():
    net = Net([BATCH_OK], [requests.ConnectionError("down")], [requests.Timeout("slow")])
    w = one_image_run(lambda imgs: provider_worker(imgs, engine="MinerU"), net)
    assert len(net.posts) == 1 and len(net.puts) == 1
    assert "check your MinerU dashboard" in w.events["issues"][0][0]


def test_mineru_batch_creation_problems_never_upload_anything():
    # Creating a batch only issues upload links; no file is sent, so nothing can be processing.
    net = Net([requests.Timeout("t")], [], [FakeResp(200)])
    mineru_run_net = lambda n: one_image_run(lambda imgs: provider_worker(imgs, engine="MinerU"), n)
    mineru_run_net(net)
    assert len(net.posts) == 3 and net.puts == []                  # bounded retry, 0 uploads
    net = Net([FakeResp(200, {"code": 0, "data": {"batch_id": "B1"}})], [], [FakeResp(200)])
    w = mineru_run_net(net)                                           # batch id but no upload links
    assert len(net.posts) == 1 and net.puts == []
    assert "B1" in w.events["issues"][0][0] and "malformed" in w.events["issues"][0][0]


def test_mineru_zip_keeps_subpaths_rewrites_links_and_blocks_traversal():
    with tempfile.TemporaryDirectory() as root:
        out = os.path.join(root, "out"); os.makedirs(out)
        base = os.path.join(out, "book")
        w = baidu_worker(); w.DOWNLOAD_FIGURES = True
        z1 = make_zip({"full.md": "![](images/a.jpg)", "images/a.jpg": b"ONE", "../evil.png": b"E"})
        z2 = make_zip({"full.md": "![](images/a.jpg)", "images/a.jpg": b"TWO"})
        with Net([], [FakeResp(200, content=z1, ctype="application/zip"), FakeResp(200, content=z2, ctype="application/zip")]):
            md1 = w.fetch_mineru_result("http://z/1", base)
            md2 = w.fetch_mineru_result("http://z/2", base)
        assert sorted(os.listdir(root)) == ["out"]
        assert md1 == "![](book_images/images/a.jpg)" and md2 == "![](book_images/images/a_2.jpg)", (md1, md2)
        assert open(os.path.join(base + "_images", "images", "a.jpg"), "rb").read() == b"ONE"
        assert os.path.exists(os.path.join(base + "_images", "evil.png"))


def test_mineru_archive_limits_apply_even_without_figure_download():
    w = baidu_worker(); w.DOWNLOAD_FIGURES = False
    saved = (app_mod.MAX_ZIP_ENTRIES, app_mod.MAX_MD_BYTES)
    try:
        app_mod.MAX_ZIP_ENTRIES = 3
        many = make_zip({f"f{i}.txt": "x" for i in range(10)} | {"full.md": "x"})
        with Net([], [FakeResp(200, content=many, ctype="application/zip")]):
            try:
                w.fetch_mineru_result("http://z", "b"); raise AssertionError("expected NoRetryError")
            except app_mod.NoRetryError as e:
                assert "entries" in str(e)
        app_mod.MAX_ZIP_ENTRIES = 5000; app_mod.MAX_MD_BYTES = 1000
        bomb = make_zip({"full.md": "A" * 2_000_000})
        assert len(bomb) < 5000
        with Net([], [FakeResp(200, content=bomb, ctype="application/zip")]):
            try:
                w.fetch_mineru_result("http://z", "b"); raise AssertionError("expected NoRetryError")
            except app_mod.NoRetryError as e:
                assert "larger" in str(e)
        # the actual decompressed bytes are capped, not just the declared size
        zf = zipfile.ZipFile(io.BytesIO(bomb))
        try:
            w._read_zip_member(zf, zf.infolist()[0], 1000); raise AssertionError("expected NoRetryError")
        except app_mod.NoRetryError:
            pass
    finally:
        app_mod.MAX_ZIP_ENTRIES, app_mod.MAX_MD_BYTES = saved


# ------------------------------------------------------------------------------ other batch-2 items
def test_textin_images_are_uploaded_with_an_image_name():
    with tempfile.TemporaryDirectory() as d:
        w = make_worker(make_images(d, 2))
        names = []

        def fake_send(data, name="document.pdf"):
            names.append(name)
            return types.SimpleNamespace(status_code=200, text="", json=lambda: {})
        w.send_textin_request = fake_send
        w.parse_textin_response = lambda j: "x"
        w.run()
        assert names and all(n.endswith(".jpg") for n in names), names


def make_pdf(path, pages):
    doc = pymupdf.open()
    for i in range(pages):
        doc.new_page().insert_text((72, 72), f"Page {i + 1}")
    doc.save(path); doc.close()


def test_native_pdf_respects_the_page_range():
    with tempfile.TemporaryDirectory() as d:
        pdf = os.path.join(d, "book.pdf"); make_pdf(pdf, 6)
        w = app_mod.RequestWorker("k", "m", "p", [], [pdf], delay_seconds=0, engine="Textin",
                                  secret_code="s", native_pdf=True, all_pages=False, start_page=2, end_page=4)
        sent = []

        def fake_send(data, name="document.pdf"):
            sent.append(data)
            return types.SimpleNamespace(status_code=200, text="", json=lambda: {})
        w.send_textin_request = fake_send
        w.parse_textin_response = lambda j: "x"
        w.run()
        part = pymupdf.open(stream=sent[0], filetype="pdf")
        assert len(part) == 3 and "Page 2" in part[0].get_text() and "Page 4" in part[2].get_text()
        w2 = app_mod.RequestWorker("k", "m", "p", [], [pdf], engine="Textin", native_pdf=True, all_pages=True)
        assert w2._native_pdf_bytes(pdf) == open(pdf, "rb").read()
        w3 = app_mod.RequestWorker("k", "m", "p", [], [pdf], engine="Textin", native_pdf=True,
                                   all_pages=False, start_page=9, end_page=10)
        try:
            w3._native_pdf_bytes(pdf); raise AssertionError("expected an error")
        except Exception as e:
            assert "outside this PDF" in str(e)


def test_baidu_task_selector_is_hidden():
    window = app_mod.GeminiApp()
    assert window.baidu_prompt_combo.isHidden()


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print("PASS", name)
            except Exception as e:
                import traceback; failed += 1; print("FAIL", name, "->", type(e).__name__, e); traceback.print_exc(limit=4)
    sys.exit(1 if failed else 0)
