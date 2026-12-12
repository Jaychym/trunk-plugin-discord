import copy
import json
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, MagicMock
from test_discord import m


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=pathlib.Path(self.tmp.name)
        self.plugin=m.Plugin({'data_dir':self.tmp.name,'config':{'dryRun':False,'transcriptWaitSeconds':180},'systems':[{'short_name':'TEST','config':{'enabled':True,'webhook':'https://discord.com/api/webhooks/123/test'}}]})
        self.log=patch.object(m,'emit').start()
        self.threads=[]

    def tearDown(self):
        self.plugin.stop.set()
        for thread in self.threads: thread.join(2)
        self.plugin.db.close()
        patch.stopall()
        self.tmp.cleanup()

    def event(self,name,text=None):
        base=self.root/name
        base.with_suffix('.m4a').write_bytes(b'audio')
        if text is not None: base.with_suffix('.transcript.json').write_text(json.dumps({'text':text}))
        return {'path':'TEST/'+name,'call':{'short_name':'TEST','talkgroup':123},'files':{'json':str(base.with_suffix('.json')),'m4a':str(base.with_suffix('.m4a'))}}

    def worker(self):
        thread=threading.Thread(target=self.plugin.worker,daemon=True)
        thread.start(); self.threads.append(thread)

    def drain(self):
        end=time.monotonic()+2
        while self.plugin.jobs.unfinished_tasks and time.monotonic()<end: time.sleep(.01)
        self.assertEqual(self.plugin.jobs.unfinished_tasks,0)

    def results(self):
        return [call.kwargs for call in self.log.call_args_list if call.args[0]=='call.result']

    def test_missing_transcripts_do_not_block_ready_call(self):
        # Reproduce all four old workers occupied by missing sidecars.
        for i in range(4): self.plugin.accept(self.event('missing'+str(i)))
        self.plugin.accept(self.event('ready','hello'))
        self.plugin.sender.send=MagicMock(return_value=(True,'sent'))
        self.plugin.scan_transcripts(); self.worker(); self.drain()
        self.assertEqual(len(self.plugin.waiting),4)
        self.assertEqual(self.results(),[{'path':'TEST/ready','outcome':'ok','message':'sent'}])

    def test_deadline_starts_at_accept_not_when_worker_gets_call(self):
        with patch.object(m.time,'monotonic',return_value=100): self.plugin.accept(self.event('missing'))
        with patch.object(m.time,'monotonic',return_value=281): self.plugin.scan_transcripts()
        self.assertFalse(self.plugin.pending)
        self.assertEqual(self.results()[0]['message'],'no transcript')

    def test_empty_transcript_finishes_without_waiting(self):
        self.plugin.accept(self.event('empty',''))
        self.plugin.scan_transcripts()
        self.assertFalse(self.plugin.pending)
        self.assertEqual(self.results()[0]['outcome'],'skipped')

    def test_partial_json_is_retried(self):
        event=self.event('partial')
        (self.root/'partial.transcript.json').write_text('{')
        self.plugin.accept(event); self.plugin.scan_transcripts()
        self.assertEqual(len(self.plugin.waiting),1)
        (self.root/'partial.transcript.json').write_text('{"text":"ready"}')
        self.plugin.scan_transcripts()
        self.assertEqual(self.plugin.jobs.qsize(),1)

    def test_expired_ready_calls_are_not_sent(self):
        with patch.object(m.time,'monotonic',return_value=100):
            self.plugin.accept(self.event('old','hello')); self.plugin.scan_transcripts()
        self.plugin.sender.send=MagicMock()
        with patch.object(m.time,'monotonic',return_value=401):
            self.worker(); self.drain()
        self.plugin.sender.send.assert_not_called()
        self.assertEqual(self.results()[0]['message'],'queue age limit reached')

    def test_batches_audio_and_individual_results(self):
        for i in range(3): self.plugin.accept(self.event(str(i),'hello '+str(i)))
        self.plugin.scan_transcripts()
        captured=[]
        def send(url,data,audio):
            body,ctype=m.request_body(data,audio)
            captured.append((data,body,ctype)); return True,'sent'
        self.plugin.sender.send=send
        self.worker(); self.drain()
        self.assertEqual(len(captured),1)
        data,body,ctype=captured[0]
        self.assertEqual(len(data['embeds']),3)
        for i in range(3):
            self.assertIn(f'files[{i}]'.encode(),body)
            self.assertIn(f'call-{i+1}.m4a'.encode(),body)
        self.assertEqual(len(self.results()),3)
        self.assertEqual(self.plugin.db.execute('select count(*) from sent').fetchone()[0],3)

    def test_batch_respects_embed_limit(self):
        for i in range(3): self.plugin.accept(self.event(str(i),'x'*3500))
        self.plugin.scan_transcripts()
        def send(url,data,audio):
            self.assertLessEqual(sum(m.embed_size(e) for e in data['embeds']),6000)
            return True,'sent'
        self.plugin.sender.send=MagicMock(side_effect=send)
        self.worker(); self.drain()
        self.assertEqual(self.plugin.sender.send.call_count,3)
        self.assertEqual(len(self.results()),3)

    def test_webhooks_never_mix(self):
        for i in range(3): self.plugin.accept(self.event(str(i),'hello'))
        list(self.plugin.waiting.values())[1]['url']='https://discord.com/api/webhooks/456/other'
        self.plugin.scan_transcripts()
        self.plugin.sender.send=MagicMock(return_value=(True,'sent'))
        self.worker(); self.drain()
        calls=self.plugin.sender.send.call_args_list
        self.assertTrue(any(c.args[0].endswith('/other') for c in calls))
        self.assertEqual(len(self.results()),3)

    def test_audio_size_limit_splits_batches(self):
        for i in range(2):
            event=self.event(str(i),'hello')
            with open(event['files']['m4a'],'wb') as f: f.truncate(5*1024*1024)
            self.plugin.accept(event)
        self.plugin.scan_transcripts()
        self.plugin.sender.send=MagicMock(return_value=(True,'sent'))
        self.worker(); self.drain()
        self.assertEqual(self.plugin.sender.send.call_count,2)

    def test_deferred_job_survives_other_batch_failure(self):
        for i in range(2): self.plugin.accept(self.event(str(i),'x'*3500))
        self.plugin.scan_transcripts()
        self.plugin.sender.send=MagicMock(side_effect=[OSError('test'),(True,'sent')])
        self.worker(); self.drain()
        self.assertEqual([r['outcome'] for r in self.results()],['failed','ok'])

    def test_capacity_includes_waiting_calls(self):
        event=self.event('missing')
        for i in range(513):
            e=copy.deepcopy(event); e['path']='TEST/'+str(i); self.plugin.accept(e)
        self.assertEqual(len(self.plugin.pending),512)
        self.assertEqual(self.results()[0]['message'],'queue full')

    def test_concurrent_workers_drain_burst_without_duplicate_results(self):
        for i in range(100): self.plugin.accept(self.event('missing'+str(i)))
        for i in range(300): self.plugin.accept(self.event('ready'+str(i),'hello'))
        self.plugin.sender.send=MagicMock(return_value=(True,'sent'))
        self.plugin.scan_transcripts()
        for _ in range(4): self.worker()
        self.drain()
        results=self.results()
        self.assertEqual(len(results),300)
        self.assertEqual(len({r['path'] for r in results}),300)
        self.assertTrue(all(r['outcome']=='ok' for r in results))
        self.assertEqual(len(self.plugin.waiting),100)
        self.assertEqual(self.plugin.db.execute('select count(*) from sent').fetchone()[0],300)

    def test_shutdown_acknowledges_pending_calls_once(self):
        hello={'type':'hello','api':1,'data_dir':self.tmp.name,'config':{'dryRun':True,'transcriptWaitSeconds':180},'systems':[{'short_name':'TEST','config':{'enabled':True}}]}
        events=[self.event('pending'+str(i)) for i in range(10)]
        for event in events: event['type']='call.concluded'
        data='\n'.join(json.dumps(x) for x in [hello,*events,{'type':'shutdown'}])+'\n'
        proc=subprocess.run([sys.executable,str(pathlib.Path(__file__).parent/'discord')],input=data,text=True,capture_output=True,timeout=5)
        self.assertEqual(proc.returncode,0,proc.stderr)
        results=[json.loads(line) for line in proc.stdout.splitlines() if json.loads(line)['type']=='call.result']
        self.assertEqual(len(results),10)
        self.assertEqual(len({r['path'] for r in results}),10)
        self.assertTrue(all(r['message']=='shutdown' for r in results))


if __name__=='__main__': unittest.main()
