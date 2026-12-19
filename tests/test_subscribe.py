import json
import os
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock
import zipfile

from bitfeed import alerts, digest, feishu
from bitfeed.domain import TZ
from bitfeed.push_config import DEFAULTS
from bitfeed.store import Store
from bitfeed.subscribe import CAREER_SEARCHES, Stop, Worker, ping_session
from test_weread import HTTP, Response

ACCOUNTS = {"accounts": [
    {"name": "北理就业", "fakeid": "Mzg5ODcwMTAyMA==", "tier": 0},
    {"name": "研会", "fakeid": "MjM5MTAwMjgwOQ==", "tier": 1},
    {"name": "民间", "fakeid": "MzIzODgyOTI5Mw==", "tier": 3}]}
JOB = "MP_WXS_3898701020"
GSU = "MP_WXS_2391002809"


class Clock:
    def __init__(self):
        self.now = time.time()

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.weread = root / "weread"
        self.weread.mkdir()
        (self.weread / "session.json").write_text(json.dumps({"cookies": {"wr_vid": "1", "wr_skey": "k", "wr_rt": "r"}}))
        self.registry = root / "accounts.json"
        self.registry.write_text(json.dumps(ACCOUNTS, ensure_ascii=False), encoding="utf-8")
        self.store = Store(root / "data")
        self.clock = Clock()

    def tearDown(self):
        self.tmp.cleanup()

    def worker(self, routes):
        self.http = HTTP(routes)
        return Worker(self.store, self.weread, self.registry, http=self.http, clock=self.clock,
                      sleep=self.clock.sleep, gap=(50, 50), body_gap=(25, 25))

    def state(self):
        return json.loads((self.weread / "scheduler.json").read_text(encoding="utf-8"))

    def test_unreadable_state_stops_worker_without_resetting_budget(self):
        path = self.weread / "scheduler.json"
        original = json.dumps({"limits": {"cooldown_until": self.clock.now + 3600, "calls": {"day": 599}}})
        path.write_text(original)
        worker = self.worker({})
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("state is not readable")):
            with self.assertRaises(PermissionError):
                worker.run(calls=3, bodies=0)
        self.assertEqual(path.read_text(), original)
        self.assertEqual(self.http.calls, [])
        path.write_text("{broken")
        with self.assertRaises(json.JSONDecodeError):
            worker.run(calls=3, bodies=0)
        self.assertEqual(path.read_text(), "{broken")

    def test_keepalive_does_not_reset_unreadable_scheduler(self):
        path = self.weread / "scheduler.json"
        original = json.dumps({"limits": {"cooldown_until": self.clock.now + 3600}})
        path.write_text(original)
        http = HTTP({})
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("state is not readable")):
            with self.assertRaises(PermissionError):
                ping_session(self.weread, http=http, clock=self.clock)
        self.assertEqual(path.read_text(), original)
        self.assertEqual(http.calls, [])

    def test_follows_then_polls_and_imports_each_new_article_once(self):
        cover = {JOB: Response({"reviewId": JOB + "_OECV7K2xG9GXr3g5l~mg", "title": "宣讲会"}),
                 GSU: Response({"reviewId": GSU + "_abcdefgh12", "title": "研会活动"})}
        by_book = lambda params: cover[params["bookId"]]
        routes = {"/web/shelf/sync": Response({"books": [{"bookId": JOB}], "synckey": 1}),
                  "/web/shelf/add": Response({"succ": 1}), "/api/mp/cover": by_book}
        first = self.worker(routes).run(calls=3, bodies=0)
        self.assertEqual(first["followed"], 1)
        self.assertEqual(first["checked"], 1)
        self.assertEqual([c[1] for c in self.http.calls], ["/web/shelf/sync", "/web/shelf/add", "/api/mp/cover"])
        self.assertEqual(self.state()["accounts"][JOB]["last_title"], "宣讲会")
        self.assertNotIn("MP_WXS_3238829295", self.state()["accounts"])
        self.clock.now += 4 * 3600
        again = self.worker({"/api/mp/cover": by_book}).run(calls=2, bodies=0)
        self.assertEqual((again["checked"], again["new"]), (2, 1))
        self.assertEqual(self.state()["accounts"][JOB]["new_total"], 1)
        rows = self.store.missing_bodies("weread")
        self.assertEqual(sorted(r["url"] for r in rows), ["https://mp.weixin.qq.com/s/OECV7K2xG9GXr3g5l_mg",
                                                          "https://mp.weixin.qq.com/s/abcdefgh12"])
        self.assertEqual({r["publication_status"] for r in rows}, {"unknown"})

    def test_career_search_recovers_secondary_posts_without_duplicating_cover(self):
        now = int(self.clock())
        self.registry.write_text(json.dumps({"accounts": [ACCOUNTS["accounts"][0]]}), encoding="utf8")
        head = {"reviewId": JOB + "_Cover12345", "title": "选调公告"}
        self.worker({"/web/shelf/sync": Response({"books": [{"bookId": JOB}]}),
                     "/api/mp/cover": Response(head)}).run(calls=2, bodies=0)
        url = "https://mp.weixin.qq.com/s?__biz=Mzg5ODcwMTAyMA%3D%3D&mid=12345&idx="
        rows = [{"title": title, "doc_url": url + str(idx), "date": now - 60}
                for idx, title in enumerate(["选调公告", "招聘 | 甲", "招聘 | 乙", "招聘 | 丙", "招聘 | 丁"], 1)]
        rows += [rows[1], dict(rows[2], doc_url=url.replace("Mzg5", "MjM5") + "6")]
        search = Response({"content": {"ret": 0, "data": [{"items": rows}]}})
        route = "/web/wx_search_broker_proxy"
        self.clock.now += 7 * 3600
        result = self.worker({"/web/shelf/sync": Response({"books": [{"bookId": JOB}]}),
                              route: search}).run(calls=2, bodies=0)
        self.assertEqual(result["new"], 4)
        self.assertEqual(len(self.store.public_articles()), 5)
        self.assertEqual(self.state()["accounts"][JOB]["search_cursor"], 1)
        self.clock.now += 301
        self.worker({"/api/mp/cover": Response(head)}).run(calls=1, bodies=0)
        self.assertEqual([c[1] for c in self.http.calls], ["/api/mp/cover"])
        self.clock.now += 7 * 3600
        rerun = self.worker({"/web/shelf/sync": Response({"books": [{"bookId": JOB}]}),
                             route: search}).run(calls=2, bodies=0)
        self.assertEqual(rerun["new"], 0)

    def test_career_rotation_moves_past_bad_search_but_respects_quota(self):
        from bitfeed.weread import WeReadError
        worker = self.worker({})
        worker.session = mock.Mock()
        worker.state = worker._load_state()
        worker.calls_left = 3
        account = dict(ACCOUNTS["accounts"][0], interval=3600, book_id=JOB)
        record = {"last_review": "cover", "search_cursor": 0}
        summary = {"new": 0, "checked": 0}
        worker.session.call.side_effect = [
            {"content": {"ret": 1}},
            {"content": {"ret": 0, "data": []}},
            WeReadError("quota", "rate_limited"),
        ]
        worker._poll(account, record, summary)
        self.assertEqual((record["search_cursor"], record["state"]), (1, "failed"))
        self.clock.now += 7 * 3600
        worker._poll(account, record, summary)
        self.assertEqual((record["search_cursor"], record["state"]), (2, "ok"))
        self.clock.now += 7 * 3600
        with self.assertRaisesRegex(Stop, "rate_limited"):
            worker._poll(account, record, summary)
        self.assertEqual(record["search_cursor"], 2)
        queries = [v.kwargs["body"]["query"] for v in worker.session.call.call_args_list]
        self.assertEqual(queries, list(CAREER_SEARCHES[:3]))
        self.assertGreater(worker.state["limits"]["cooldown_until"], self.clock())

    def test_career_rotation_round_trip_recovers_secondary_posts_from_empty_store(self):
        # Replay the observed issue indices with synthetic titles and URLs, without manual imports.
        account = dict(ACCOUNTS["accounts"][0], interval=3600, book_id=JOB)
        worker = self.worker({})
        worker.session = mock.Mock()
        worker.state = worker._load_state()
        ts = int(self.clock())
        url = "https://mp.weixin.qq.com/s?__biz=Mzg5ODcwMTAyMA%3D%3D&mid=56789&idx="

        def search(method, path, body):
            indices = {"北理就业 研究所": [2, 3, 4], "北理就业 清算": [5],
                       "北理就业 定向招聘": [4], "北理就业 校园招聘正式启动": [3]}.get(body["query"], [])
            items = [{"title": f"招聘｜单位{i}", "date": ts - 60, "doc_url": url + str(i)} for i in indices]
            return {"content": {"ret": 0, "data": [{"items": items}]}}

        worker.session.call.side_effect = search
        record = {"last_review": "cover"}
        summary = {"new": 0, "checked": 0}
        for _ in CAREER_SEARCHES:
            worker.calls_left = 1
            worker._poll(account, record, summary)
            self.clock.now += 7 * 3600
        self.assertEqual((summary["new"], record["search_cursor"]), (4, 0))
        r = digest.build(self.store, now=self.clock(), use_model=False)
        pages = digest.card_pages(r, "https://example.org/test.docx")
        self.assertTrue(pages[0][1]["expanded"])
        text = pages[0][1]["elements"][0]["content"]
        self.assertEqual([text.count(url + str(i)) for i in range(2, 6)], [1, 1, 1, 1])

    def test_career_year_phrase_follows_the_recruitment_cycle_and_wraps(self):
        for month, year in ((6, 2026), (7, 2027), (12, 2027)):
            worker = self.worker({})
            self.clock.now = datetime(2026, month, 3, 12, tzinfo=TZ).timestamp()
            worker.session = mock.Mock()
            worker.state = worker._load_state()
            worker.calls_left = 1
            worker.session.call.return_value = {"content": {"ret": 0, "data": []}}
            record = {"last_review": "cover", "search_cursor": len(CAREER_SEARCHES) - 1}
            account = dict(ACCOUNTS["accounts"][0], interval=3600, book_id=JOB)
            worker._poll(account, record, {"checked": 0, "new": 0})
            self.assertEqual(worker.session.call.call_args.kwargs["body"]["query"], f"北理就业 {year}年度校园招聘")
            self.assertEqual(record["search_cursor"], 0)

    def test_career_continuations_keep_secondary_links_and_respect_schedule_budget(self):
        from bitfeed.weread import WeReadError
        url = "https://mp.weixin.qq.com/s?__biz=Mzg5ODcwMTAyMA%3D%3D&mid=12345&idx="

        def result(indices, offset):
            rows = [{"doc_url": url+str(idx), "date": int(self.clock()) - 3600,
                     "title": f"招聘｜第{idx}家公司"} for idx in indices]
            return {"content": {"ret": 0, "continueFlag": 1, "offset": offset,
                                "searchID": "sample-search", "cookies": "opaque-test-token", "data": [{"items": rows}]}}

        account = dict(ACCOUNTS["accounts"][0], interval=3600, book_id=JOB)
        worker = self.worker({})
        worker.session = mock.Mock()
        worker.state = worker._load_state()
        worker.calls_left = 3
        record = {"last_review": "cover"}
        summary = {"new": 0, "checked": 0}
        worker.session.call.side_effect = [result([2], 18), result([2, 3], 33), result([4, 5], 48)]
        worker._poll(account, record, summary)
        self.assertEqual(summary, {"new": 4, "checked": 1})
        self.assertEqual((record["search_hits"], record["search_pages"], record["search_cursor"]), (4, 3, 1))
        self.assertNotIn("opaque-test-token", json.dumps(record))
        bodies = [c.kwargs["body"] for c in worker.session.call.call_args_list]
        self.assertEqual([b["offset"] for b in bodies], [0, 18, 33])
        self.assertEqual([b.get("searchid") for b in bodies], [None, "sample-search", "sample-search"])
        self.assertNotIn("sample-search", json.dumps(record))
        self.assertEqual([b["searchcookies"] for b in bodies], ["", "opaque-test-token", "opaque-test-token"])
        self.assertEqual(worker.calls_left, 0)
        report = digest.build(self.store, now=self.clock(), use_model=False)
        card = digest.card(report, "https://example.org/check.docx")
        for idx in range(2, 6):
            self.assertEqual(card.count(url + str(idx)), 1)
        # A later-page quota stop preserves all articles already stored.
        self.clock.now += 7 * 3600
        worker.calls_left = 3
        worker.session.call.side_effect = [result([6], 18), WeReadError("quota", "rate_limited")]
        with self.assertRaisesRegex(Stop, "rate_limited"):
            worker._poll(account, record, summary)
        self.assertEqual(len(self.store.public_articles()), 5)
        self.assertEqual(record["search_cursor"], 2)
        self.assertGreater(worker.state["limits"]["cooldown_until"], self.clock())

    def test_search_ends_on_stale_offset_and_does_not_request_an_extra_page(self):
        for budget, offsets in ((1, [0]), (3, [0, 18])):
            worker = self.worker({})
            worker.session = mock.Mock()
            worker.state = worker._load_state()
            worker.calls_left = budget
            account = dict(ACCOUNTS["accounts"][0], interval=3600, book_id=JOB)
            worker.session.call.return_value = {"content": {"ret": 0, "data": [], "offset": 18,
                                                             "searchID": "test-search", "cookies": "test", "continueFlag": 1}}
            worker._poll(account, {"last_review": "cover"}, {"new": 0, "checked": 0})
            self.assertEqual([c.kwargs["body"]["offset"] for c in worker.session.call.call_args_list], offsets)

    def test_picture_post_stops_consuming_body_slots(self):
        now = int(self.clock.now)
        self.store.import_articles([{
            "url": "https://mp.weixin.qq.com/s/picturepost01", "title": "只有图片的讲座",
            "source": "经济学院", "published_at": now, "publication_status": "unknown",
            "kind": "wechat", "origin": "weread", "body_status": "title_only"}])
        worker = self.worker({})
        worker.state = worker._load_state()
        worker.body_gap = (0, 0)
        empty = {"body": "", "published_at": now, "title": "只有图片的讲座", "canonical": ""}
        with mock.patch("bitfeed.article_page.fetch", return_value=empty) as fetch:
            for _ in range(3):
                worker._fetch_bodies(2, {"bodies": 0})
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(self.store.missing_bodies("weread"), [])
        with self.store.connection() as conn:
            status = conn.execute("SELECT body_status FROM articles").fetchone()["body_status"]
        self.assertEqual(status, "no_text")

    def test_quota_answer_sets_persistent_backoff(self):
        routes = {"/web/shelf/sync": Response({"books": [{"bookId": JOB}, {"bookId": GSU}]}),
                  "/api/mp/cover": Response({"errCode": -2014})}
        result = self.worker(routes).run(calls=3, bodies=0)
        self.assertEqual(result["stopped"], "rate_limited")
        limits = self.state()["limits"]
        self.assertGreater(limits["cooldown_until"], self.clock.now)
        calls = len(self.http.calls)
        self.assertEqual(self.worker(routes).run()["stopped"], "cooldown")
        self.assertEqual(len(self.http.calls), 0)
        self.assertEqual(calls, 2)

    def test_expired_login_stops_and_is_reported(self):
        routes = {"/web/shelf/sync": Response({"errCode": -2012}), "/web/login/renewal": Response({"errCode": -2013})}
        result = self.worker(routes).run(calls=3, bodies=0)
        self.assertEqual(result["stopped"], "auth_expired")
        self.assertEqual(self.state()["session"]["state"], "auth_expired")
        found = alerts.conditions(self.weread, Path(self.tmp.name) / "wechat")
        self.assertIn("weread_login", found)

    def test_paces_calls_and_attaches_page_body_with_real_date(self):
        routes = {"/web/shelf/sync": Response({"books": [{"bookId": JOB}, {"bookId": GSU}]}),
                  "/api/mp/cover": Response({"reviewId": JOB + "_OECV7K2xG9GXr3g5l~mg", "title": "讲座报名"})}
        page = {"body": "报名截止：2026年11月20日", "published_at": 1762740000, "title": "讲座报名", "canonical": ""}
        start = self.clock.now
        with mock.patch("bitfeed.article_page.fetch", return_value=page):
            result = self.worker(routes).run(calls=2, bodies=1)
        self.assertEqual(result["bodies"], 1)
        self.assertGreaterEqual(self.clock.now - start, 50)
        self.assertEqual(self.store.missing_bodies("weread"), [])
        article = self.store.public_articles(days=4000)[0]
        self.assertEqual(article["publication_status"], "known")
        self.assertEqual(article["published_at"], 1762740000)
        audit = json.loads(self.store.metadata()["weread_audit"])
        self.assertEqual({a["scope"] for a in audit}, {"weread_latest"})

    def test_ping_session_renews_only_after_expired_key(self):
        http = HTTP({"/web/shelf/sync": Response({"books": [], "synckey": 1})})
        status = ping_session(self.weread, http=http, clock=self.clock)
        self.assertEqual(status["state"], "ok")
        self.assertEqual([c[1] for c in http.calls], ["/web/shelf/sync"])
        self.assertEqual(json.loads((self.weread / "scheduler.json").read_text(encoding="utf-8"))["session"]["state"], "ok")

        http = HTTP({"/web/shelf/sync": [Response({"errCode": -2012}), Response({"books": [], "synckey": 1})],
                     "/web/login/renewal": Response({"succ": 1}, cookies=[("wr_skey", "fresh")])})
        status = ping_session(self.weread, http=http, clock=self.clock)
        self.assertEqual(status["state"], "ok")
        self.assertEqual([c[1] for c in http.calls], ["/web/shelf/sync", "/web/login/renewal", "/web/shelf/sync"])
        self.assertEqual(json.loads((self.weread / "session.json").read_text(encoding="utf-8"))["cookies"]["wr_skey"], "fresh")

    def test_ping_session_skips_during_cooldown(self):
        (self.weread / "scheduler.json").write_text(json.dumps({
            "session": {"state": "ok"}, "limits": {"cooldown_until": self.clock() + 3600}}), encoding="utf-8")
        http = HTTP({"/web/shelf/sync": Response({"books": [], "synckey": 1})})
        self.assertEqual(ping_session(self.weread, http=http, clock=self.clock)["state"], "cooldown")
        self.assertEqual(http.calls, [])

    def test_ping_session_missing_login_is_auth_missing(self):
        (self.weread / "session.json").unlink()
        status = ping_session(self.weread, clock=self.clock)
        self.assertEqual(status["state"], "auth_missing")
        self.assertEqual(json.loads((self.weread / "scheduler.json").read_text(encoding="utf-8"))["session"]["state"], "auth_missing")


class DigestAlertTest(unittest.TestCase):
    def setUp(self):
        hook = mock.patch.dict(os.environ, {"FEISHU_TEST_WEBHOOK": "https://open.feishu.cn/open-apis/bot/v2/hook/unit-test"})
        hook.start()
        self.addCleanup(hook.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name)
        now = int(time.time())
        day = lambda offset: (datetime.now(TZ) + timedelta(days=offset)).strftime("%Y-%m-%d")
        self.talk_day = day(3)
        job = "https://job.bit.edu.cn/f/recruitmentinfo/show?recruitmentId="
        self.store.import_articles([
            {"url": "https://mp.weixin.qq.com/s/aaaaaaaaaa1", "title": "2027届选调生宣讲会", "source": "北理就业",
             "published_at": now - 40*86400, "origin": "weread", "body": "活动日期："+day(3)},
            {"url": "https://mp.weixin.qq.com/s/aaaaaaaaaa2", "title": "篮球赛圆满落幕", "source": "BITYOUTH",
             "published_at": now - 3600, "origin": "weread"},
            {"url": "https://mp.weixin.qq.com/s/aaaaaaaaaa3", "title": "秋日的校园", "source": "北京理工大学",
             "published_at": now - 3600, "origin": "weread"},
            {"url": "https://www.bit.edu.cn/tzgg17/zcgg/x.htm", "title": "红外无损检测系统采购更正公告", "source": "北理工主页",
             "published_at": now - 3600, "kind": "site"},
            {"url": "https://math.bit.edu.cn/x.htm", "title": "关于开展第六届费振勇奖学金评选的通知", "source": "数学学院",
             "published_at": now - 40*86400, "kind": "site", "body": "申请截止："+day(5)},
            {"url": "https://job.bit.edu.cn/f/recruitmentFair/show?id=talk1", "title": "某研究所2027届宣讲会",
             "source": "北理就业官网·宣讲会", "published_at": now, "publication_status": "unknown",
             "origin": "official_server", "kind": "official",
             "body": f"活动开始（官网字段）：{self.talk_day} 14:00:00",
             "source_event_start": f"{self.talk_day} 14:00:00"},
            {"url": "https://job.bit.edu.cn/f/bilateralchosefair/show?id=old1",
             "title": "（因疫情原因暂缓举办）北京理工大学2022届毕业生秋季综合招聘会",
             "source": "北理就业官网·双选会", "published_at": now, "publication_status": "unknown",
             "origin": "official_server", "kind": "official",
             "body": "活动开始（官网字段）：2021-10-27 14:00:00", "source_event_start": "2021-10-27 14:00:00"},
            {"url": job + "new1", "title": "本周新上的校园招聘", "source": "北理就业官网·招聘职位",
             "published_at": now - 2 * 86400, "origin": "official_server", "kind": "official",
             "body": "招聘有效截止（官网字段）：2099-01-15 00:00:00",
             "source_application_deadline": "2099-01-15 00:00:00"},
            {"url": job + "old1", "title": "一个多月前的校园招聘", "source": "北理就业官网·招聘职位",
             "published_at": now - 40 * 86400, "origin": "official_server", "kind": "official",
             "body": "招聘有效截止（官网字段）：2099-05-04 00:00:00",
             "source_application_deadline": "2099-05-04 00:00:00"},
            {"url": job + "soon1", "title": "三天后截止的校园招聘", "source": "北理就业官网·招聘职位",
             "published_at": now - 40 * 86400, "origin": "official_server", "kind": "official",
             "body": f"招聘有效截止（官网字段）：{day(3)} 00:00:00",
             "source_application_deadline": f"{day(3)} 00:00:00"}])
        answers=[]
        for a in self.store.candidates():
            if a['title'] not in ('2027届选调生宣讲会','关于开展第六届费振勇奖学金评选的通知'):
                continue
            scholarship='奖学金' in a['title']
            answers.append({'article_id':a['id'],'source_hash':a['source_hash'],'category':'academic',
                'event_status':'actionable','score':90,'confidence':.95,'summary':'活动与申请预告','next_step':'核对原文参与条件',
                'reason':'原文日期明确','deadline':day(5) if scholarship else None,'deadline_evidence':day(5) if scholarship else '',
                'event_date':None if scholarship else day(3),'event_date_evidence':'' if scholarship else day(3)})
        self.store.apply_classifications({'items':answers},'fixture-editor')

    def tearDown(self):
        self.tmp.cleanup()

    def titles(self, built, group):
        return [a["title"] for a in built["groups"][group]]

    def test_weekly_uses_future_action_dates_and_keeps_old_valid_posts(self):
        built = digest.build(self.store, use_model=False)
        main=[a['title'] for key,rows in built['groups'].items() if key!='leads' for a in rows]
        self.assertCountEqual(main,['2027届选调生宣讲会','关于开展第六届费振勇奖学金评选的通知','某研究所2027届宣讲会'])
        self.assertCountEqual(self.titles(built,'leads'),['本周新上的校园招聘','三天后截止的校园招聘'])
        everything = json.dumps(built["groups"], ensure_ascii=False)
        for gone in ("圆满落幕", "采购", "暂缓举办", "一个多月前"):
            self.assertNotIn(gone, everything)
        text = digest.card(built, "http://example/weekly.docx")
        self.assertIn("活动 " + self.talk_day, text)
        self.assertRegex(digest._short(self.talk_day), r"^\d{4}年")
        self.assertIn("http://example/weekly.docx", text)
        self.assertTrue(built["title"].startswith("北理双周活动汇总（学术先锋号） · "))
        self.assertNotIn("暂缓举办", json.dumps(self.store.public_articles(days=4000), ensure_ascii=False))

    def test_model_verdicts_shape_the_card_and_the_word_file(self):
        calls = []

        def ask(store, query, limit, system):
            calls.append(query.splitlines()[0])
            if query.startswith("BITFEED_WEEKLY_SUMMARY_V1"):
                return json.dumps({"items": [], "summary": "本周重点是奖学金申请。"}), "school"
            items = []
            for line in query.splitlines():
                if not line[:1].isdigit():
                    continue
                n, label, source, when, title = line.split("｜", 4)
                items.append({"n": int(n), "keep": title != "2027届选调生宣讲会", "star": "奖学金" in title,
                              "note": "可申请" if "奖学金" in title else ""})
            return json.dumps({"items": items}), "school"

        with mock.patch.object(digest, "SITE_DIR", Path(self.tmp.name) / "site"), \
                mock.patch("requests.Session.post", return_value=Response({"code": 0})) as send:
            result = digest.send(self.store, "test", ask=ask)
        self.assertEqual(result["model"], "ok")
        self.assertEqual(calls, ["BITFEED_WEEKLY_V1", "BITFEED_WEEKLY_SUMMARY_V1"])
        text = feishu.preview([json.loads(send.call_args.kwargs["data"])["card"]["body"]["elements"]])
        self.assertIn("本周重点是奖学金申请。", text)
        self.assertTrue(any(h in text for h in ("活动 · ", "近期截止或举办")))
        self.assertIn("费振勇奖学金评选的通知", text)
        self.assertNotIn("秋日的校园", text)
        files = list((Path(self.tmp.name) / "site" / "weekly").glob("bit-weekly-*.docx"))
        self.assertEqual(len(files), 1)
        self.assertIn(files[0].name, text)
        with zipfile.ZipFile(files[0]) as archive:
            document = archive.read("word/document.xml").decode("utf-8")
            rels = archive.read("word/_rels/document.xml.rels").decode("utf-8")
        self.assertIn("本周新上的校园招聘", document)
        self.assertIn("投递截止待核实", document)
        self.assertIn("本周新上的校园招聘", text)
        self.assertNotIn("一个多月前的校园招聘", document)
        self.assertNotIn("三天后截止的校园招聘", document)
        self.assertIn("未列入有效活动清单", document)
        self.assertIn("本周五前即将截止/举办", document)
        self.assertIn("编辑复核提示", document)
        self.assertIn("2027届选调生宣讲会", document)
        self.assertNotIn("秋日的校园", document)
        self.assertIn("job.bit.edu.cn", rels)

    def test_cut_off_model_answer_keeps_the_verdicts_that_arrived_whole(self):
        entries = [{"id": i, "label": "每日", "source": "s", "date": "", "title": f"t{i}"} for i in range(1, 4)]
        cut = '{"items":[{"n":1,"keep":false,"star":false,"note":"回顾"},{"n":2,"keep":true,"star":true,"note":"可报名"},{"n":3,"ke'
        verdicts, summary, state = digest._editor(self.store, entries, ask=lambda *a, **k: (cut, "school"))
        self.assertEqual(verdicts[1]["keep"], False)
        self.assertEqual(verdicts[2]["star"], True)
        self.assertNotIn(3, verdicts)
        self.assertEqual(state, "partial")

    def test_window_advances_only_after_delivery_and_model_trouble_keeps_everything(self):
        def broken(*args, **kwargs):
            raise RuntimeError("school API unavailable")

        with mock.patch.object(digest, "SITE_DIR", Path(self.tmp.name) / "site"):
            with mock.patch("requests.Session.post", return_value=Response({"code": 19001})):
                failed = digest.send(self.store, "test", ask=broken)
            self.assertEqual(failed["model"], "unavailable")
            self.assertNotIn("digest:window_end", self.store.metadata())
            with mock.patch("requests.Session.post", return_value=Response({"code": 0})) as send:
                digest.send(self.store, "test", ask=broken)
        self.assertIn("未能参与", feishu.preview([json.loads(send.call_args.kwargs["data"])["card"]["body"]["elements"]]))
        self.assertIn("digest:window_end", self.store.metadata())
        again = digest.build(self.store, use_model=False)
        main=[a['title'] for key,rows in again['groups'].items() if key!='leads' for a in rows]
        self.assertIn('2027届选调生宣讲会',main)
        self.assertIn('某研究所2027届宣讲会',main)

    def test_week_rollover_and_receipt_from_previous_release(self):
        from bitfeed.feishu import send
        wednesday = datetime(2026, 11, 11, 16, 52, tzinfo=TZ)
        tuesday = datetime(2026, 11, 24, 9, tzinfo=TZ).timestamp()
        with mock.patch("requests.Session.post", return_value=Response({"code": 0})) as post, \
                mock.patch("bitfeed.feishu.now_iso", return_value=wednesday.isoformat()), \
                mock.patch.object(digest, "SITE_DIR", Path(self.tmp.name)), \
                mock.patch.object(digest, "_editor", return_value=({}, "", "skipped")):
            send(self.store, "legacy", ["old article", "weekly:2026-11-11"])
            with mock.patch.object(digest, "build", side_effect=AssertionError("already delivered")):
                self.assertTrue(digest.send(self.store, now=tuesday-1, cfg=DEFAULTS)["duplicate"])
            self.assertFalse(digest.send(self.store, now=tuesday, cfg=DEFAULTS)["duplicate"])
            with mock.patch.object(digest, "build", side_effect=AssertionError("already delivered")):
                self.assertTrue(digest.send(self.store, now=tuesday+86400, cfg=DEFAULTS)["duplicate"])
            self.assertEqual(post.call_count, 2)
            self.assertEqual(int(self.store.metadata()["digest:window_end"]), tuesday)

    def test_ambiguous_weekly_receipt_survives_rerun(self):
        import requests
        with mock.patch("requests.Session.post", side_effect=requests.Timeout) as post, \
                mock.patch.object(digest, "SITE_DIR", Path(self.tmp.name)), \
                mock.patch.object(digest, "_editor", return_value=({}, "", "skipped")):
            now = time.time()
            self.assertEqual(digest.send(self.store, now=now)["state"], "unknown")
            with mock.patch.object(digest, "build", side_effect=AssertionError("cannot resend")):
                result = digest.send(self.store, now=now)
            self.assertEqual(result["state"], "unknown")
            self.assertTrue(result["duplicate"])
            self.assertNotIn("digest:window_end", self.store.metadata())
            post.assert_called_once()

    @mock.patch.dict(os.environ, {'BITFEED_MP_LOGIN_REQUIRED':'true'})
    def test_alerts_repeat_at_most_every_12_hours_and_announce_recovery(self):
        wechat = Path(self.tmp.name) / "wechat"
        wechat.mkdir()
        weread = Path(self.tmp.name) / "weread"
        weread.mkdir()
        (wechat / "keepalive.json").write_text(json.dumps({"state": "auth_expired"}))
        sent = []
        send = lambda title, text, template="orange": sent.append(title) or "sent"
        alerts.run(self.store, weread, wechat, send=send)
        alerts.run(self.store, weread, wechat, send=send)
        self.assertEqual(sent, ["北理消息站 · 公众号后台登录已失效"])
        (wechat / "keepalive.json").write_text(json.dumps({"state": "ok", "expires_at": time.time() + 4 * 86400}))
        alerts.run(self.store, weread, wechat, send=send)
        self.assertEqual(sent[-1], "北理消息站 · 已恢复")

    @mock.patch.dict(os.environ, {'BITFEED_MP_LOGIN_REQUIRED':'false'})
    def test_optional_search_login_does_not_request_scanning_or_fake_a_recovery(self):
        wechat=Path(self.tmp.name)/'wechat';wechat.mkdir()
        weread=Path(self.tmp.name)/'weread';weread.mkdir()
        (wechat/'keepalive.json').write_text(json.dumps({'state':'auth_expired'}))
        self.store.set_meta('alert:mp_login',time.time())
        sent=[]
        alerts.run(self.store,weread,wechat,send=lambda *a,**kw:sent.append(a) or 'sent')
        self.assertEqual(sent,[])
        self.assertEqual(float(self.store.metadata()['alert:mp_login']),0)
        (weread/'scheduler.json').write_text(json.dumps({'session':{'state':'auth_expired'}}))
        self.assertIn('weread_login',alerts.conditions(weread,wechat))

    def test_public_collection_alerts_on_a_stalled_run_or_a_long_failing_source_but_not_a_page_cap(self):
        now = time.time()
        iso = lambda hours: datetime.fromtimestamp(now - hours * 3600, TZ).isoformat(timespec="seconds")
        audit = [{"name": "数学学院", "state": "partial", "last_successful_at": iso(1)},
                 {"name": "外国语学院", "state": "error", "last_successful_at": iso(60)}]
        meta = {"last_collection": iso(1), "source_audit": json.dumps(audit, ensure_ascii=False)}
        found = alerts.public_conditions(meta, now)
        self.assertEqual(list(found), ["public_failing"])
        self.assertIn("外国语学院", found["public_failing"][1])
        self.assertNotIn("数学学院", found["public_failing"][1])
        self.assertEqual(list(alerts.public_conditions(dict(meta, last_collection=iso(40)), now)), ["public_stalled"])
        audit[1]["last_successful_at"] = iso(2)
        self.assertEqual(alerts.public_conditions(dict(meta, source_audit=json.dumps(audit)), now), {})


class RegistryTest(unittest.TestCase):
    def test_seed_accounts_have_unique_fakeids(self):
        from bitfeed import accounts
        rows = accounts.load(include_disabled=True)
        fakeids = [a["fakeid"] for a in rows]
        self.assertEqual(len(fakeids), len(set(fakeids)))
        self.assertGreaterEqual(len(rows), 50)
        self.assertIn("北理工自动化学院", {a["name"] for a in rows})


if __name__ == "__main__":
    unittest.main()
