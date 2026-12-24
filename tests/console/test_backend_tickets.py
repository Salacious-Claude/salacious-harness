import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock


TEMPLATES = Path(__file__).resolve().parents[2] / 'templates'
spec = importlib.util.spec_from_file_location('backend', TEMPLATES / 'console/backend.py')
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)

TICKETS = [dict(id='T-0001', kind='bug', status='open', project='demo', age='3m', title='First', legacy_id=None),
           dict(id='T-0002', kind='idea', status='open', project='demo', age='1h', title='Second', legacy_id=None)]
TICKET = dict(id='T-0001', kind='bug', status='open', project='demo', title='First',
              events=[dict(event='created', at='2026-12-22T10:00:00.000Z')])

# The fake script records each argv in HX_TICKETS_DIR, then prints canned text.
FAKE_CLI = '''import json, os, sys
with open(os.path.join(os.environ['HX_TICKETS_DIR'], 'calls.jsonl'), 'a') as stream:
    stream.write(json.dumps(sys.argv[1:]) + '\\n')
print(%r)
sys.exit(%d)
'''


class TicketsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name) / 'project'
        self.script = self.project / '.claude/harness/ticket_cli.py'
        self.script.parent.mkdir(parents=True)
        store = tempfile.TemporaryDirectory()
        self.addCleanup(store.cleanup)
        self.calls_file = Path(store.name) / 'calls.jsonl'
        for patch in (mock.patch.object(b, 'PROJECT', self.project),
                      mock.patch.dict(os.environ, HX_TICKETS_DIR=store.name)):
            patch.start()
            self.addCleanup(patch.stop)

    def install_cli(self, output, code=0):
        self.script.write_text(FAKE_CLI % (output, code))

    def calls(self):
        if not self.calls_file.exists():
            return []
        return [json.loads(line) for line in self.calls_file.read_text().splitlines()]

    def test_handle_routes_ticket_requests(self):
        for kind in ('tickets', 'ticket'):
            service = b.Service.__new__(b.Service)
            service.generation = 1
            service.feed_lock, service.feed_busy = threading.Lock(), set()
            with mock.patch.object(service, 'feed_probe') as probe:
                service.handle(dict(v=b.VERSION, id=1, generation=1, session='$1', pane='', type=kind))
                for thread in threading.enumerate():
                    if thread is not threading.current_thread():
                        thread.join(2)
            self.assertEqual(probe.call_args[0][0], kind)

    def test_tickets_list_ok(self):
        self.install_cli(json.dumps(TICKETS))
        self.assertEqual(b.tickets_reply('tickets', {}), dict(available=True, tickets=TICKETS))
        b.tickets_reply('tickets', dict(status='open', project='demo', kind='bug'))
        b.tickets_reply('tickets', dict(status='', project=7, kind=None))
        self.assertEqual(self.calls(), [
            ['list', '--json'],
            ['list', '--status', 'open', '--project', 'demo', '--kind', 'bug', '--json'],
            ['list', '--json']])

    def test_ticket_show_ok(self):
        self.install_cli(json.dumps(TICKET))
        self.assertEqual(b.tickets_reply('ticket', dict(id='T-0001')), dict(available=True, ticket=TICKET))
        self.assertEqual(self.calls(), [['show', 'T-0001', '--json']])

    def test_ticket_bad_id_rejected(self):
        self.install_cli(json.dumps(TICKET))
        for ticket_id in ('T-1', 'X-0001', '../T-0001', 'T-0001\n', 'T-0001/..', '', 1, None):
            with self.subTest(id=ticket_id):
                self.assertEqual(b.tickets_reply('ticket', dict(id=ticket_id)),
                                 dict(available=False, error='bad id'))
        self.assertEqual(b.tickets_reply('ticket', {}), dict(available=False, error='bad id'))
        self.assertEqual(self.calls(), [])  # The CLI never ran.

    def test_tickets_unavailable_cases(self):
        cases = (('missing script', None, 0), ('invalid JSON', 'not json', 0),
                 ('non-zero exit', None, 3))
        for kind, message, canned in (('tickets', {}, TICKETS), ('ticket', dict(id='T-0001'), TICKET)):
            self.script.unlink(missing_ok=True)
            for name, output, code in cases:
                with self.subTest(kind=kind, case=name):
                    if name != 'missing script':
                        # A failing script still prints valid JSON, so only its exit code can reject it.
                        self.install_cli(json.dumps(canned) if output is None else output, code)
                    self.assertEqual(b.tickets_reply(kind, message), dict(available=False))

    def test_dispatch_kind_chain_tickets(self):
        self.install_cli(json.dumps(TICKETS))
        self.assertEqual(b.feed_reply('tickets', dict(kind='tickets')), dict(available=True, tickets=TICKETS))
        self.assertEqual(self.calls(), [['list', '--json']])  # The dispatch kind is not a filter.


if __name__ == '__main__':
    unittest.main()
