import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from bitfeed import digest, feishu
from bitfeed.store import Store


HOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/local-fake"


def report(count=46):
    r = digest.build(pool=[], use_model=False)
    for i in range(count):
        source = "北理就业" if i < 13 else "北理就业官网·招聘职位" if i < 43 else "北理就业官网·实习信息"
        r["groups"]["leads"].append({
            "title": f"招聘｜企业{i}校园招聘", "source": source,
            "url": f"https://example.org/post?mid=12345&idx={i}&sn=" + "b" * 40,
            "id": f"post-{i}", "job_posted_at": 10000000 - i,
            "when": "2026-12-15 发布，投递截止待核实",
        })
    return r


def response(code):
    resp = Mock(status_code=200)
    resp.json.return_value = {"code": code}
    return resp


@patch.dict(os.environ, {"FEISHU_TEST_WEBHOOK": HOOK, "FEISHU_TEST_SIGNING_SECRET": "fake"})
class FeishuJobTests(unittest.TestCase):
    def test_all_links_in_the_scheduled_message_and_receipts(self):
        r = report()
        with tempfile.TemporaryDirectory() as tmp, patch.object(digest, "SITE_DIR", Path(tmp)), \
                patch("requests.Session.post", return_value=response(0)) as post:
            store = Store(Path(tmp) / "data")
            result = digest.send(store, "test", report=r)
            self.assertEqual((result["state"], result["jobs"], result["cards_sent"]), ("sent", 46, 1))
            self.assertTrue(digest.send(store, "test", report=r)["duplicate"])
            post.assert_called_once()
            body = post.call_args.kwargs["data"]
            self.assertLess(len(body), 20000)
            payload = json.loads(body)
            self.assertIn("sign", payload)
            elements = payload["card"]["body"]["elements"]
            self.assertTrue(elements[1]["expanded"])
            self.assertFalse(elements[2]["expanded"])
            self.assertIn("投递截止待核实", elements[0]["content"])
            text = feishu.preview([elements])
            for entry in r["groups"]["leads"]:
                self.assertEqual(text.count(entry["url"]), 1)
            with store.connection() as db:
                self.assertEqual(db.execute("select count(*) from delivered_articles where article_id like 'post-%'").fetchone()[0], 46)

    def test_only_first_page_connect_timeout_allows_next_scheduled_attempt(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(digest, "SITE_DIR", Path(tmp)), \
                patch("requests.Session.post", side_effect=[requests.ConnectTimeout(), response(0)]) as post:
            store = Store(Path(tmp) / "data")
            r = report()
            failed = digest.send(store, "test", report=r)
            self.assertEqual((failed["state"], failed["cards_sent"]), ("rejected", 0))
            self.assertNotIn("digest:window_end", store.metadata())
            self.assertEqual(digest.send(store, "test", report=r)["state"], "sent")
            self.assertTrue(digest.send(store, "test", report=r)["duplicate"])
            self.assertEqual(post.call_count, 2)

    @patch("bitfeed.feishu.time.sleep")
    def test_timeouts_after_possible_acceptance_must_not_replay_cards(self, sleep):
        for errors in ([requests.ReadTimeout()], [response(0), requests.ConnectTimeout()]):
            with self.subTest(sent=len(errors)-1), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(digest, "SITE_DIR", Path(tmp)), \
                    patch("requests.Session.post", side_effect=errors) as post:
                store = Store(Path(tmp) / "data")
                r = report(260)
                result = digest.send(store, "test", report=r)
                self.assertEqual((result["state"], result["cards_sent"]), ("unknown", len(errors)-1))
                self.assertTrue(digest.send(store, "test", report=r)["duplicate"])
                self.assertEqual(post.call_count, len(errors))

    @patch("bitfeed.feishu.time.sleep")
    def test_large_edition_splits_links_without_losing_any_in_direct_send(self, sleep):
        r = report(355)
        pages = digest.card_pages(r, "https://example.org/test.docx")
        http = Mock()
        http.post.return_value = response(0)
        result = feishu.send_direct(HOOK, pages, r["title"], signing_secret="fake", session=http)
        self.assertGreater(result["cards_sent"], 1)
        self.assertEqual(result["cards_sent"], len(pages))
        received = []
        for call in http.post.call_args_list:
            body = call.kwargs["data"]
            self.assertLessEqual(len(body), 20000)
            received.append(json.loads(body)["card"]["body"]["elements"])
        self.assertEqual(received, pages)
        preview = feishu.preview(received)
        for job in r["groups"]["leads"]:
            self.assertEqual(preview.count(f"[{job['title']}]({job['url']})"), 1)

    @patch("bitfeed.feishu.time.sleep")
    def test_partial_send_does_not_replay_first_card(self, sleep):
        r = report(300)
        with tempfile.TemporaryDirectory() as tmp, patch.object(digest, "SITE_DIR", Path(tmp)), \
                patch("requests.Session.post", side_effect=[response(0), response(19001)]) as post:
            store = Store(Path(tmp) / "data")
            first = digest.send(store, "test", report=r)
            self.assertEqual((first["state"], first["cards_sent"]), ("unknown", 1))
            self.assertNotIn("digest:window_end", store.metadata())
            self.assertTrue(digest.send(store, "test", report=r)["duplicate"])
            self.assertEqual(post.call_count, 2)
