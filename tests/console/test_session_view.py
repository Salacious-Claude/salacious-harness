import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]

spec = importlib.util.spec_from_file_location('session_view', REPO / 'templates/console/session_view.py')
sv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sv)


# Synthetic records in the transcript's shape; no real transcript content.
def owner(uuid, text, **extra):
    return dict(dict(type='user', uuid=uuid, timestamp='2026-12-23T10:00:00Z',
                     message=dict(role='user', content=text)), **extra)


def reply(uuid, *blocks, **extra):
    return dict(dict(type='assistant', uuid=uuid, timestamp='2026-12-23T10:00:01Z',
                     message=dict(role='assistant', model='model-x', content=list(blocks),
                                  usage=dict(input_tokens=10, cache_read_input_tokens=200,
                                             cache_creation_input_tokens=30, output_tokens=5))), **extra)


def text(value):
    return dict(type='text', text=value)


def tool_use(tool, name, data):
    return dict(type='tool_use', id=tool, name=name, input=data)


def tool_result(uuid, tool, content, is_error=False):
    return dict(type='user', uuid=uuid, timestamp='2026-12-23T10:00:02Z',
                message=dict(role='user', content=[dict(type='tool_result', tool_use_id=tool, content=content,
                                                        is_error=is_error)]))


def line(record):
    return (json.dumps(record) + '\n').encode()


def append(path, *records):
    with open(path, 'ab') as f:
        for record in records:
            f.write(record if isinstance(record, bytes) else line(record))


class SessionViewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'session.jsonl')

    def test_cursor_reads_incrementally_and_keeps_partial_line(self):
        cursor = sv.ViewCursor(self.path)
        self.assertEqual(cursor.read(), [])                     # no file yet: nothing, no reset
        second = line(reply('u2', dict(type='thinking', thinking='hidden'), text('**hello**')))
        append(self.path, owner('u1', 'first prompt'), second[:25])
        items = cursor.read()
        self.assertEqual([(i['kind'], i['id'], i['text']) for i in items], [('owner', 'u1', 'first prompt')])
        self.assertEqual(cursor.read(), [])                     # the unfinished line is kept, not parsed
        append(self.path, second[25:], b'not json\n', line(owner('m1', 'meta text', isMeta=True)),
               line(owner('s1', 'side', isSidechain=True)), line(dict(type='summary', summary='x')))
        items = cursor.read()
        self.assertEqual([(i['kind'], i['id'], i['text']) for i in items], [('reply', 'u2:1', '**hello**')])
        self.assertFalse(items[0]['truncated'])
        self.assertEqual(cursor.read(), [])
        # ids are stable: a second reader of the same file gives the same ids
        self.assertEqual([i['id'] for i in sv.ViewCursor(self.path).read()], ['u1', 'u2:1'])

        store = sv.ViewStore(self.path)
        got = store.since(None)
        self.assertEqual(([i['id'] for i in got['items']], got['reset']), (['u1', 'u2:1'], False))
        append(self.path, owner('u3', 'next'))
        got = store.since('u2:1')
        self.assertEqual(([i['id'] for i in got['items']], got['reset']), (['u3'], False))
        self.assertEqual(store.since('u3'), dict(items=[], reset=False))
        got = store.since('never-seen')
        self.assertEqual(([i['id'] for i in got['items']], got['reset']), (['u1', 'u2:1', 'u3'], True))

    def test_tool_use_pairs_with_result_and_edit_diff(self):
        store = sv.ViewStore(self.path)
        append(self.path, owner('u1', 'change it'),
               reply('a1', text('On it.'), tool_use('t1', 'Edit', dict(file_path='/x/a.py', old_string='one\n',
                                                                         new_string='two\n'))))
        items = store.since(None)['items']
        self.assertEqual([i['kind'] for i in items], ['owner', 'reply', 'tool'])
        card = items[2]
        self.assertEqual((card['id'], card['name'], card['summary']), ('tool:t1', 'Edit', '/x/a.py'))
        self.assertEqual((card['result'], card['done'], card['is_error']), (None, False, False))
        self.assertEqual((card['diff']['old'], card['diff']['new'], card['diff']['path']),
                         ('one\n', 'two\n', '/x/a.py'))
        self.assertNotIn('one', card['input'])                  # the diff sides are not repeated in the input text
        self.assertEqual(json.loads(card['input']), dict(file_path='/x/a.py'))

        append(self.path, tool_result('r1', 't1', 'edited'), reply('a2', text('Done.')))
        got = store.since('tool:t1')                            # the same card comes back with its result
        self.assertFalse(got['reset'])
        self.assertEqual([i['id'] for i in got['items']], ['tool:t1', 'a2:0'])
        self.assertEqual((got['items'][0]['result'], got['items'][0]['done']), ('edited', True))
        self.assertEqual([i['id'] for i in store.since(None)['items']], ['u1', 'a1:0', 'tool:t1', 'a2:0'])
        self.assertEqual([i['id'] for i in store.since('a2:0')['items']], [])

        # use and result read in one call: one card, already paired; a result without its use is dropped
        append(self.path,
               reply('a3', tool_use('t2', 'Write', dict(file_path='/x/b.txt', content='new file\n')),
                     tool_use('t3', 'MultiEdit', dict(file_path='/x/c.py', edits=[
                         dict(old_string='a', new_string='b'), dict(old_string='c', new_string='d')])),
                     tool_use('t4', 'Bash', dict(command='ls   -l\n/tmp', description=''))),
               tool_result('r2', 't2', [dict(type='text', text='written')]),
               tool_result('r3', 't4', 'no such dir', is_error=True),
               tool_result('r4', 'orphan', 'lost'))
        cards = {i['id']: i for i in store.since('a2:0')['items']}
        self.assertEqual(sorted(cards), ['tool:t2', 'tool:t3', 'tool:t4'])
        self.assertEqual((cards['tool:t2']['diff']['old'], cards['tool:t2']['diff']['new'],
                          cards['tool:t2']['result']), ('', 'new file\n', 'written'))
        self.assertEqual(cards['tool:t3']['diff']['hunks'], [dict(old='a', new='b'), dict(old='c', new='d')])
        self.assertEqual((cards['tool:t3']['diff']['old'], cards['tool:t3']['diff']['new'],
                          cards['tool:t3']['done']), ('a\nc', 'b\nd', False))
        self.assertEqual((cards['tool:t4']['summary'], cards['tool:t4']['diff'], cards['tool:t4']['is_error'],
                          cards['tool:t4']['result']), ('ls -l /tmp', None, True, 'no such dir'))

    def test_reset_on_replaced_or_shrunk_file(self):
        cursor = sv.ViewCursor(self.path)
        store = sv.ViewStore(self.path)
        append(self.path, owner('u1', 'one'), owner('u2', 'two'))
        self.assertEqual([i['id'] for i in cursor.read()], ['u1', 'u2'])
        self.assertEqual(len(store.since(None)['items']), 2)

        other = os.path.join(self.tmp.name, 'other.jsonl')      # replaced: another file under the same name
        append(other, owner('n1', 'new one'))
        os.replace(other, self.path)
        items = cursor.read()
        self.assertEqual([i.get('id', i['kind']) for i in items], ['reset', 'n1'])
        got = store.since('u2')
        self.assertEqual(([i['id'] for i in got['items']], got['reset']), (['n1'], True))
        self.assertEqual(cursor.read(), [])

        append(self.path, owner('n2', 'a much longer second line of the new file'))
        self.assertEqual([i['id'] for i in cursor.read()], ['n2'])
        with open(self.path, 'wb') as f:                        # shrunk in place: same inode, fewer bytes
            f.write(line(owner('s1', 'x')))
        items = cursor.read()
        self.assertEqual([i.get('id', i['kind']) for i in items], ['reset', 's1'])
        got = store.since('n1')
        self.assertEqual(([i['id'] for i in got['items']], got['reset']), (['s1'], True))

        os.remove(self.path)                                    # disappeared
        self.assertEqual(cursor.read(), [dict(kind='reset')])
        self.assertEqual(cursor.read(), [])
        self.assertEqual(store.since('s1'), dict(items=[], reset=True))
        append(self.path, owner('b1', 'back'))
        self.assertEqual([i['id'] for i in cursor.read()], ['b1'])

    def test_caps_truncate_text_and_images_are_refs_only(self):
        store = sv.ViewStore(self.path)
        big = 'x' * (40 * 1024)
        body = 'QUJD' * 64                                      # base64 body of a small image
        huge = 'A' * (sv.IMAGE_CAP * 4 // 3 + 8)                # decodes to more than 4 MiB
        append(self.path,
               reply('a1', tool_use('t1', 'Bash', dict(command=big)),
                     tool_use('t2', 'Edit', dict(file_path='/x/a', old_string=big, new_string='\u00e9' * 20000)),
                     tool_use('t3', 'Read', dict(file_path='/x/shot.png'))),
               tool_result('r1', 't1', big),
               tool_result('r3', 't3', [dict(type='text', text='a screenshot'),
                                        dict(type='image', source=dict(type='base64', media_type='image/png',
                                                                       data=body))]),
               owner('u1', [dict(type='text', text='look'),
                            dict(type='image', source=dict(type='base64', media_type='image/jpeg', data=body))]))
        self.assertEqual(len(store.since(None)['items']), 4)
        # appended later: one record over the 2 MiB tail of a first read
        append(self.path, reply('a2', tool_use('t4', 'Read', dict(file_path='/x/huge.png'))),
               tool_result('r4', 't4', [dict(type='image', source=dict(type='base64', media_type='image/png',
                                                                       data=huge))]))
        self.assertEqual([i['id'] for i in store.since('u1')['items']], ['tool:t4'])
        items = {i['id']: i for i in store.since(None)['items']}
        bash, edit = items['tool:t1'], items['tool:t2']
        self.assertTrue(bash['truncated'])
        self.assertLessEqual(len(bash['input'].encode()), sv.TEXT_CAP)
        self.assertEqual(len(bash['result'].encode()), sv.TEXT_CAP)
        self.assertTrue(edit['truncated'])
        self.assertEqual(len(edit['diff']['old'].encode()), sv.TEXT_CAP)
        self.assertLessEqual(len(edit['diff']['new'].encode()), sv.TEXT_CAP)
        edit['diff']['new'].encode()                            # cut on a character boundary
        self.assertFalse(items['tool:t3']['truncated'])
        self.assertLessEqual(len(bash['summary']), sv.SUMMARY_CHARS)

        # image bodies never travel with the items: refs only
        self.assertEqual(items['tool:t3']['images'], [dict(id='tool:t3', index=0, media_type='image/png')])
        self.assertEqual(items['tool:t3']['result'], 'a screenshot')
        self.assertEqual(items['u1']['images'], [dict(id='u1', index=0, media_type='image/jpeg')])
        self.assertEqual(items['u1']['text'], 'look')
        sent = json.dumps(store.since(None))
        self.assertNotIn(body, sent)
        self.assertLess(len(sent), 200 * 1024)
        self.assertEqual(store.image(dict(id='tool:t3', index=0)), dict(media_type='image/png', data=body))
        self.assertEqual(store.image(items['u1']['images'][0]), dict(media_type='image/jpeg', data=body))
        with self.assertRaisesRegex(ValueError, 'too large'):   # over 4 MiB: refused
            store.image(items['tool:t4']['images'][0])
        for ref in (dict(id='tool:t3', index=1), dict(id='nope', index=0), dict(id='tool:t1', index=0), None):
            with self.assertRaisesRegex(ValueError, 'unknown image'):
                store.image(ref)

        # at most 2000 items are kept; an id that was dropped is unknown, so it resets
        many = os.path.join(self.tmp.name, 'many.jsonl')
        append(many, *[owner('m%d' % n, 'line %d' % n) for n in range(sv.MAX_ITEMS + 100)])
        kept = sv.ViewStore(many)
        got = kept.since(None)['items']
        self.assertEqual((len(got), got[0]['id'], got[-1]['id']), (sv.MAX_ITEMS, 'm100', 'm%d' % (sv.MAX_ITEMS + 99)))
        self.assertTrue(kept.since('m5')['reset'])

        # the first read takes only the last 2 MiB of a long transcript
        long = os.path.join(self.tmp.name, 'long.jsonl')
        append(long, *[owner('l%d' % n, 'p' * 2048) for n in range(1600)])
        self.assertGreater(os.path.getsize(long), sv.TAIL_BYTES)
        first = sv.ViewCursor(long)
        items = first.read()
        self.assertTrue(0 < len(items) < 1100)
        self.assertEqual((items[-1]['id'], first.offset), ('l1599', os.path.getsize(long)))
        self.assertNotIn('l0', [i['id'] for i in items])

    def test_header_facts_null_when_source_absent(self):
        keys = {'model', 'effort', 'context', 'five_hour', 'week', 'tokens', 'permission_mode', 'bg_shells',
                'park', 'wait'}
        for empty in (sv.header_facts(None, None, None, None, None), sv.header_facts({}, {}, {}, '', None),
                      sv.header_facts({}, {}, {}, None, sv.ViewCursor(self.path))):
            self.assertEqual(set(empty), keys)
            self.assertEqual(set(empty.values()), {None})

        # an idle or stopped state is no source for a header value: nothing is guessed from it
        facts = sv.header_facts(dict(state='idle'), dict(busy='idle', zone='ok'), dict(state='idle', tool=None), None,
                                None)
        self.assertEqual(set(facts.values()), {None})

        ledger = dict(total=123456, today=789)
        facts = sv.header_facts(dict(tokens=ledger, park='until 2026-12-24 09:00', week=dict(used=41)),
                                dict(model='model-live', effort='high', tokens=91000, five_hour=dict(used=12),
                                     permission_mode='auto', bg_shells=2), dict(state='working'), 'busy', None)
        self.assertEqual(facts, dict(model='model-live', effort='high', context=91000, five_hour=dict(used=12),
                                     week=dict(used=41), tokens=ledger, permission_mode='auto', bg_shells=2,
                                     park='until 2026-12-24 09:00', wait='busy'))
        self.assertEqual(sv.header_facts({}, dict(bg_shells=0), {}, 'input', None)['bg_shells'], 0)

        # the transcript stands in for what the telemetry does not carry, and never wins over it
        append(self.path, owner('u1', 'go', permissionMode='plan'), reply('a1', text('ok'), effort='medium'))
        store = sv.ViewStore(self.path)
        store.since(None)
        facts = store.header_facts({}, {}, {}, 'input')
        self.assertEqual((facts['model'], facts['effort'], facts['context'], facts['permission_mode'], facts['wait']),
                         ('model-x', 'medium', 240, 'plan', 'input'))
        self.assertEqual((facts['tokens'], facts['five_hour'], facts['week'], facts['bg_shells'], facts['park']),
                         (None, None, None, None, None))
        facts = sv.header_facts({}, dict(model='model-live', tokens=5), {}, None, store.cursor)
        self.assertEqual((facts['model'], facts['context'], facts['effort']), ('model-live', 5, 'medium'))


if __name__ == '__main__':
    unittest.main()
