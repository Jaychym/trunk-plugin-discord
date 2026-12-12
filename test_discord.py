import importlib.machinery
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from unittest.mock import MagicMock, patch
import io

HERE=pathlib.Path(__file__).resolve().parent
loader=importlib.machinery.SourceFileLoader('discord_plugin',str(HERE/'discord'))
spec=importlib.util.spec_from_loader(loader.name,loader)
m=importlib.util.module_from_spec(spec); loader.exec_module(m)

class Tests(unittest.TestCase):
    def test_manifest(self):
        d=json.loads(subprocess.check_output([sys.executable,str(HERE/'discord'),'--describe']))
        self.assertEqual(d['api'],1); self.assertIn('call.concluded',d['subscribe']); self.assertTrue(d['config']['properties']['webhook']['x-secret'])
    def test_filters(self):
        self.assertTrue(m.matches(514,[])); self.assertTrue(m.matches(514,['500-520'])); self.assertFalse(m.matches(514,['515'])); self.assertTrue(m.matches(514,['*']))
    def test_urls(self):
        self.assertTrue(m.webhook_valid('https://discord.com/api/webhooks/123/abc_def'))
        self.assertFalse(m.webhook_valid('https://discord.com.evil.test/api/webhooks/123/abc'))
        self.assertFalse(m.webhook_valid('http://discord.com/api/webhooks/123/abc'))
    def test_transcript_and_multipart(self):
        with tempfile.TemporaryDirectory() as td:
            base=pathlib.Path(td)/'test'; audio=base.with_suffix('.m4a'); audio.write_bytes(b'audio')
            base.with_suffix('.transcript.json').write_text(json.dumps({'text':'test @everyone'}))
            event={'path':'SYSTEM-A/test','call':{'talkgroup':514,'short_name':'SYSTEM-A'},'files':{'json':str(base.with_suffix('.json')),'m4a':str(audio)}}
            text=m.wait_transcript(event,0,threading.Event()); self.assertEqual(text,'test @everyone')
            payload=m.payload(event,text,m.audio_file(event)); self.assertEqual(payload['allowed_mentions'],{'parse':[]})
            body,ctype=m.request_body(payload,audio); self.assertIn(b'files[0]',body); self.assertIn(b'audio',body); self.assertIn('multipart/form-data',ctype)
    def test_http_success_and_permanent_error(self):
        sender=m.Sender(threading.Event()); sender.opener=MagicMock()
        response=sender.opener.open.return_value.__enter__.return_value; response.headers={}
        self.assertEqual(sender.send('https://discord.com/api/webhooks/123/token',{},None),(True,'sent'))
        sender.opener.open.side_effect=urllib.error.HTTPError('https://discord.com/api/webhooks/123/token',401,'unauthorized',{},None)
        self.assertEqual(sender.send('https://discord.com/api/webhooks/123/token',{},None),(False,'HTTP 401'))
    def test_sender_pacing_and_rate_limit_retry(self):
        clock=[0.0]
        stop=MagicMock()
        stop.is_set.return_value=False
        def wait(seconds):
            clock[0]+=seconds
            return False
        stop.wait.side_effect=wait
        sender=m.Sender(stop,2.2)
        sender.opener=MagicMock()
        starts=[]
        response=MagicMock()
        response.__enter__.return_value.headers={'X-RateLimit-Limit':'5','X-RateLimit-Remaining':'4','X-RateLimit-Reset-After':'2'}
        def open_request(*args,**kwargs):
            starts.append(clock[0])
            if len(starts)<=6:
                raise urllib.error.HTTPError('https://discord.com/api/webhooks/123/secret',429,'limited',{'Retry-After':'3'},io.BytesIO(b'{"retry_after":3}'))
            return response
        sender.opener.open.side_effect=open_request
        with patch.object(m.time,'monotonic',side_effect=lambda:clock[0]), patch.object(m,'emit') as log:
            self.assertEqual(sender.send('https://discord.com/api/webhooks/123/secret',{},None),(True,'sent'))
            self.assertEqual(sender.send('https://discord.com/api/webhooks/123/secret',{},None),(True,'sent'))
            self.assertTrue(all(b-a>=3.0 for a,b in zip(starts[:6],starts[1:7])))
            self.assertGreaterEqual(starts[7]-starts[6],2.19)
            self.assertIn('X-RateLimit-Limit=5',str(log.call_args_list))
            self.assertNotIn('secret',str(log.call_args_list))
    def test_protocol_dryrun(self):
        with tempfile.TemporaryDirectory() as td:
            p=pathlib.Path(td); (p/'call.transcript.json').write_text('{"text":"dispatch test"}')
            (p/'call.m4a').write_bytes(b'test')
            hello={'type':'hello','api':1,'config':{'dryRun':True,'transcriptWaitSeconds':0},'systems':[{'index':0,'short_name':'SYSTEM-A','config':{'enabled':True}}],'data_dir':td}
            proc=subprocess.Popen([sys.executable,str(HERE/'discord')],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
            try:
                def send(d): proc.stdin.write(json.dumps(d)+'\n'); proc.stdin.flush()
                def read(): return json.loads(proc.stdout.readline())
                send(hello); self.assertEqual(read()['type'],'ready'); self.assertEqual(read()['type'],'status')
                send({'type':'call.concluded','path':'SYSTEM-A/call','system':0,'call':{'short_name':'SYSTEM-A','talkgroup':514},'files':{'json':str(p/'call.json'),'m4a':str(p/'call.m4a')}})
                log=read(); self.assertIn('transcript=True audio=True',log['message']); self.assertEqual(read()['outcome'],'skipped')
                send({'type':'call.concluded','path':'SYSTEM-B/call','system':1,'call':{'short_name':'SYSTEM-B','talkgroup':514},'files':{}}); self.assertEqual(read()['message'],'system or talkgroup filter')
                send({'type':'shutdown'}); proc.communicate(timeout=5); self.assertEqual(proc.returncode,0)
            finally:
                if proc.poll() is None: proc.kill(); proc.communicate()

if __name__=='__main__': unittest.main()
