"""Standalone tests for the session picker with temporary project and account paths."""

import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from session_pick import mangle, pick, tmux_owns_project


class SessionPickTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / 'project.folder_1'
        self.home = self.base / 'home'
        self.state = self.base / 'state'
        for directory in (self.root, self.home, self.state):
            directory.mkdir()

    def transcript(self, config_dir, name, mtime, content='{}\n'):
        project = re.sub(r'[^A-Za-z0-9]', '-', str(self.root))
        path = config_dir / 'projects' / project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
        os.utime(path, (mtime, mtime))
        return path

    def test_tmux_name_matches_case_insensitive(self):
        self.assertTrue(tmux_owns_project('project', 'PrOjEcT', self.home, self.root))
        self.assertFalse(tmux_owns_project('project', 'project-2', self.home, self.root))

    def test_tmux_pane_path_matches_root_when_name_differs(self):
        alias = self.base / 'project-link'
        alias.symlink_to(self.root, target_is_directory=True)
        self.assertTrue(tmux_owns_project('project', 'other', alias, self.root))

    def test_pick_takes_newest_main_transcript_when_no_recorded_sid(self):
        self.assertEqual(mangle('/project.folder_1'), '-project-folder-1')
        recorded_dir = self.base / 'recorded-account'
        env_dir = self.base / 'env-account'
        home_dir = self.home / '.claude-other'
        (self.state / 'session_config_dir').write_text(str(recorded_dir) + '\n', encoding='utf-8')
        self.transcript(recorded_dir, 'older.jsonl', 100)
        self.transcript(env_dir, 'middle.jsonl', 200)
        newest = self.transcript(home_dir, 'newest.jsonl', 300)
        self.transcript(self.home / 'unrelated-account', 'unrelated.jsonl', 400)
        other_project = home_dir / 'projects' / 'other-project'
        other_project.mkdir()
        (other_project / 'foreign.jsonl').write_text('{}\n', encoding='utf-8')
        env = {'CLAUDE_CONFIG_DIR': str(env_dir)}

        self.assertEqual(pick(self.state, self.root, env, self.home),
                         dict(sid='newest', config_dir=str(home_dir), reason='newest main transcript'))
        newest.unlink()
        self.assertEqual(pick(self.state, self.root, env, self.home),
                         dict(sid='middle', config_dir=str(env_dir), reason='newest main transcript'))
        self.assertEqual(pick(self.state, self.root, {}, self.home),
                         dict(sid='older', config_dir=str(recorded_dir), reason='newest main transcript'))

    def test_pick_never_returns_agent_or_sidechain_transcript(self):
        config_dir = self.home / '.claude'
        main = self.transcript(config_dir, 'main.jsonl', 100, '{}\n' * 20 + '{"isSidechain": true}\n')
        self.transcript(config_dir, 'agent-test.jsonl', 200)
        self.transcript(config_dir, 'headless.jsonl', 500, '{}\n' * 3 + '{"entrypoint": "sdk-cli"}\n')
        self.transcript(config_dir, 'main/subagents/nested.jsonl', 300)
        self.transcript(config_dir, 'sidechain.jsonl', 400, '{}\n' * 4 + '{"isSidechain": true}\n')
        (self.state / 'session').write_text('sidechain\n', encoding='utf-8')

        self.assertEqual(pick(self.state, self.root, {}, self.home),
                         dict(sid='main', config_dir=str(config_dir), reason='newest main transcript'))
        main.unlink()
        self.assertEqual(pick(self.state, self.root, {}, self.home),
                         dict(sid='', config_dir='', reason='no earlier conversation found: starting new'))

    def test_pick_prefers_newer_transcript_over_stale_recorded_sid(self):
        state = self.base / 'override-state'
        state.mkdir()
        config_dir = self.home / '.claude'
        newer_dir = self.home / '.claude-other'
        (self.state / 'session').write_text('newer\n', encoding='utf-8')
        (state / 'session').write_text('recorded\n', encoding='utf-8')
        self.transcript(config_dir, 'recorded.jsonl', 100)
        recorded = self.transcript(newer_dir, 'recorded.jsonl', 100)
        records = state / 'sessions'
        records.mkdir()
        (records / 'recorded.json').write_text(json.dumps({'transcript': str(recorded), 'time': 999}),
                                              encoding='utf-8')
        newer = self.transcript(newer_dir, 'newer.jsonl', 100)
        env = {'HARNESS_STATE_DIR': str(state)}

        self.assertEqual(pick(self.state, self.root, env, self.home),
                         dict(sid='recorded', config_dir=str(newer_dir), reason='recorded session'))
        os.utime(newer, (200, 200))
        self.assertEqual(pick(self.state, self.root, env, self.home),
                         dict(sid='newer', config_dir=str(newer_dir), reason='newest main transcript'))


if __name__ == '__main__':
    unittest.main()
