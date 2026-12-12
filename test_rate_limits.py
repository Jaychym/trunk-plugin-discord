import io
from contextlib import closing
import json
import pathlib
import sqlite3
import tempfile
import unittest
import urllib.error
from unittest.mock import MagicMock, patch
from test_discord import m


URL='https://discord.com/api/webhooks/123/secret'
OTHER='https://discord.com/api/webhooks/456/other'


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        self.now=0.0
        self.stop=MagicMock()
        self.stop.is_set.return_value=False
        self.stop.wait.side_effect=self.wait
        self.patches=[patch.object(m.time,'monotonic',side_effect=lambda:self.now),
                      patch.object(m.time,'time',side_effect=lambda:1000+self.now),
                      patch.object(m,'emit')]
        for p in self.patches: p.start()
        self.addCleanup(lambda:[p.stop() for p in reversed(self.patches)])
        self.starts=[]

    def wait(self,seconds):
        self.now+=seconds
        return False

    def response(self,headers=None):
        response=MagicMock()
        response.__enter__.return_value.headers=headers or {}
        return response

    def error(self,status=429,headers=None,body=None):
        raw=body if isinstance(body,bytes) else json.dumps(body or {}).encode()
        return urllib.error.HTTPError(URL,status,'test',headers or {},io.BytesIO(raw))

    def sender(self,responses,state_path=None):
        sender=m.Sender(self.stop,state_path=state_path)
        replies=iter(responses)
        def send(*args,**kwargs):
            self.starts.append(self.now)
            reply=next(replies)
            if isinstance(reply,Exception): raise reply
            return reply
        sender.opener=MagicMock()
        sender.opener.open.side_effect=send
        return sender

    def test_fractional_retry_uses_longer_header_or_body(self):
        for header,body in [('6.75',3.5),('3.5',6.75)]:
            with self.subTest(header=header):
                sender=self.sender([self.error(headers={'Retry-After':header},body={'retry_after':body}),self.response()])
                self.assertTrue(sender.send(URL,{},None)[0])
                self.assertGreaterEqual(self.starts[-1]-self.starts[-2],6.9-1e-9)

    def test_invalid_json_or_delay_cannot_shorten_header(self):
        for body in [b'not json',b'[]',{'retry_after':float('nan')},{'retry_after':-2},{'retry_after':float('inf')}]:
            with self.subTest(body=body):
                sender=self.sender([self.error(headers={'Retry-After':'7'},body=body),self.response()])
                self.assertTrue(sender.send(URL,{},None)[0])
                self.assertGreaterEqual(self.starts[-1]-self.starts[-2],7.15-1e-9)

    def test_invalid_header_uses_valid_body(self):
        sender=self.sender([self.error(headers={'Retry-After':'NaN'},body={'retry_after':8.5}),self.response()])
        self.assertTrue(sender.send(URL,{},None)[0])
        self.assertGreaterEqual(self.starts[1],8.65)

    def test_exhausted_success_delays_other_webhook(self):
        sender=self.sender([self.response({'X-RateLimit-Remaining':'0','X-RateLimit-Reset-After':'8.25'}),self.response()])
        self.assertTrue(sender.send(URL,{},None)[0])
        self.assertTrue(sender.send(OTHER,{},None)[0])
        self.assertGreaterEqual(self.starts[1],8.4)

    def test_absolute_reset_fallback(self):
        sender=self.sender([self.response({'X-RateLimit-Remaining':'0','X-RateLimit-Reset':'1012.5'}),self.response()])
        sender.send(URL,{},None); sender.send(URL,{},None)
        self.assertGreaterEqual(self.starts[1],12.65)

    def test_relative_reset_preferred_over_wall_clock(self):
        sender=self.sender([self.response({'X-RateLimit-Remaining':'0','X-RateLimit-Reset':'9999','X-RateLimit-Reset-After':'4'}),self.response()])
        sender.send(URL,{},None); sender.send(URL,{},None)
        self.assertAlmostEqual(self.starts[1],4.15)

    def test_exhausted_error_also_delays_next_request(self):
        sender=self.sender([self.error(500,{'X-RateLimit-Remaining':'0','X-RateLimit-Reset-After':'9'}),self.response()])
        self.assertTrue(sender.send(URL,{},None)[0])
        self.assertGreaterEqual(self.starts[1],9.15)

    def test_long_global_cooldown_survives_failed_call_and_restart(self):
        with tempfile.TemporaryDirectory() as td:
            path=pathlib.Path(td)/'rate.sqlite'
            sender=self.sender([self.error(headers={'Retry-After':'240','X-RateLimit-Global':'true'},body={'retry_after':240,'global':True})],path)
            self.assertFalse(sender.send(URL,{},None)[0])
            self.assertFalse(sender.send(OTHER,{},None)[0])
            self.assertEqual(len(self.starts),1)
            self.now=100
            restarted=self.sender([self.response()],path)
            self.assertTrue(restarted.send(OTHER,{},None)[0])
            self.assertGreaterEqual(self.starts[-1],240.15)

    def test_shared_limit_with_remaining_tokens_still_waits(self):
        sender=self.sender([self.error(headers={'X-RateLimit-Scope':'shared','X-RateLimit-Remaining':'9','Retry-After':'10'},body={'retry_after':9.5}),self.response()])
        self.assertTrue(sender.send(URL,{},None)[0])
        self.assertGreaterEqual(self.starts[1],10.15)

    def test_blocked_webhooks_stay_blocked_across_restart_and_aliases(self):
        for status in (401,403,404):
            with self.subTest(status=status),tempfile.TemporaryDirectory() as td:
                path=pathlib.Path(td)/'rate.sqlite'
                sender=self.sender([self.error(status)],path)
                self.assertEqual(sender.send(URL,{},None),(False,f'HTTP {status}'))
                self.assertIn('blocked',sender.send(URL,{},None)[1])
                restarted=self.sender([self.response()],path)
                alias='https://discordapp.com/api/v10/webhooks/123/secret/?thread_id=789'
                self.assertIn('blocked',restarted.send(alias,{},None)[1])
                restarted.opener.open.assert_not_called()
                self.assertTrue(restarted.send(OTHER,{},None)[0])
                with closing(sqlite3.connect(path)) as db:
                    rows=list(db.execute('SELECT key,status FROM blocked_webhooks'))
                self.assertEqual(rows[0][1],status)
                self.assertNotIn('secret',str(rows))

    def test_all_invalid_hints_fall_back_to_safe_pacing(self):
        sender=self.sender([self.error(headers={'Retry-After':'invalid'},body={'retry_after':-1}),self.response()])
        self.assertTrue(sender.send(URL,{},None)[0])
        self.assertGreaterEqual(self.starts[1],2.2)

    def test_shutdown_interrupts_cooldown(self):
        sender=self.sender([])
        sender.next_at=50
        self.stop.wait.side_effect=None
        self.stop.wait.return_value=True
        self.assertEqual(sender.send(URL,{},None),(False,'shutdown'))
        sender.opener.open.assert_not_called()


if __name__=='__main__': unittest.main()
