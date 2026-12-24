"""Tests for tool_rules.py. Plain asserts; run from the repo root:
python3 templates/harness/tests/test_tool_rules.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tool_rules  # noqa: E402

N = 0
ROOT = ''
GIT_CALLS = []


def fake_dirty(cwd):
    GIT_CALLS.append(cwd)
    return ' M x'


def fake_clean(cwd):
    GIT_CALLS.append(cwd)
    return ''


def fake_boom(cwd):
    GIT_CALLS.append(cwd)
    raise RuntimeError('git exploded')


def bash(cmd, **extra):
    p = {'tool_name': 'Bash', 'tool_input': {'command': cmd}}
    p.update(extra)
    return p


def tool(name, **ti):
    return {'tool_name': name, 'tool_input': ti}


def refused(payload, rule, *frags, config=None):
    global N
    r = tool_rules.check(payload, ROOT, config)
    assert r[0] == rule, (payload, r)
    for f in frags:
        assert f in r[1], (f, r)
    N += 1


def allowed(payload, config=None):
    global N
    r = tool_rules.check(payload, ROOT, config)
    assert r == ('', ''), (payload, r)
    N += 1


def main():
    global ROOT, N
    orig_git = tool_rules.git_status_porcelain
    orig_rules = list(tool_rules.RULES)
    tool_rules.git_status_porcelain = fake_dirty
    try:
        with tempfile.TemporaryDirectory() as tmp:
            ROOT = os.path.realpath(tmp)
            os.makedirs(os.path.join(ROOT, 'docs'))
            os.makedirs(os.path.join(ROOT, 'notes'))
            os.makedirs(os.path.join(ROOT, '.claude', 'harness', 'state'))
            resume = os.path.join(ROOT, 'docs', 'RESUME.md')
            body = ('# Resume\n\n## CP1\nfirst block\n\n'
                    '## CP2\nsecond block\nmore text\n')
            with open(resume, 'w') as fh:
                fh.write(body)
            custom = os.path.join(ROOT, 'notes', 'R.md')
            with open(custom, 'w') as fh:
                fh.write(body)
            run(resume, custom)
    finally:
        tool_rules.git_status_porcelain = orig_git
        tool_rules.RULES[:] = orig_rules
    print('tool_rules: %d passed' % N)


def run(resume, custom):
    # ---- 1 agent_tier
    frags = ('./hx route run "<slice contract>" --test "CMD"',
             'ROUTE RUN BLOCKED: <why>')
    for st in ('worker', 'general-purpose', 'claude', 'fork',
               'caveman:cavecrew-builder'):
        refused(tool('Agent', subagent_type=st, prompt='do x'),
                'agent_tier', *frags, st)
    refused(tool('Task', subagent_type='worker', prompt='x'), 'agent_tier', *frags)
    refused(tool('Agent', prompt='x'), 'agent_tier', *frags, 'general-purpose')
    # read-only audits are pointed at the explorer, which the guard allows
    refused(tool('Agent', subagent_type='general-purpose', model='opus', prompt='audit'),
            'agent_tier', "subagent_type 'explorer'", 'no model override')
    refused(tool('Agent', subagent_type='', prompt='x'), 'agent_tier',
            'general-purpose')
    refused(tool('Agent', subagent_type='explorer', model='opus', prompt='x'),
            'agent_tier', *frags, 'explorer')
    refused(tool('Agent', subagent_type='tester', model='fable', prompt='x'),
            'agent_tier')
    allowed(tool('Agent', subagent_type='planner', model='opus', prompt='x'))
    for st in ('explorer', 'tester', 'planner', 'Explore',
               'claude-code-guide'):
        allowed(tool('Agent', subagent_type=st, prompt='x'))
    allowed(tool('Agent', subagent_type='worker',
                 prompt='intro\nROUTE RUN BLOCKED: route run crashed\nrest'))
    allowed(tool('Agent', subagent_type='general-purpose',
                 prompt='NEEDS OPUS: hard design problem'))
    refused(tool('Agent', subagent_type='worker', prompt='ROUTE RUN BLOCKED: ab'),
            'agent_tier')
    refused(tool('Agent', subagent_type='worker',
                 prompt='ROUTE RUN BLOCKED:\nlong text on next line'),
            'agent_tier')
    allowed(tool('Agent', subagent_type='worker', prompt='x'),
            {'tool_rules': {'off': ['agent_tier']}})
    refused({'tool_name': 'Agent', 'tool_input': 'garbage'}, 'agent_tier')

    # ---- 2 secret_read
    nv = 'Never print key values'
    refused(tool('Read', file_path='/proj/.env'), 'secret_read', nv)
    refused(tool('Read', file_path='.env.local'), 'secret_read', nv)
    refused(tool('Read', file_path='/proj/sub/.env.production'), 'secret_read', nv)
    allowed(tool('Read', file_path='/proj/.env.example'))
    allowed(tool('Read', file_path='/proj/.env.sample'))
    allowed(tool('Read', file_path='/proj/README.md'))
    refused(tool('Read', file_path='/home/u/.gemini/antigravity-oauth-token.json'),
            'secret_read', nv)
    refused(tool('Grep', pattern='antigravity-oauth-token', path='/x'),
            'secret_read', nv)
    refused(bash('cat .env'), 'secret_read', nv)
    refused(bash('head -n 3 .env.production'), 'secret_read', nv)
    refused(bash('tail -f ./app/.env'), 'secret_read', nv)
    refused(bash('less .env.local'), 'secret_read', nv)
    refused(bash('xxd .env'), 'secret_read', nv)
    refused(bash('cat < .env'), 'secret_read', nv)
    refused(bash('ls && cat .env | wc -c'), 'secret_read', nv)
    allowed(bash('cat .env.example'))
    allowed(bash('cat README.md'))
    refused(bash('env'), 'secret_read', nv)
    refused(bash('printenv'), 'secret_read', nv)
    refused(bash('env | sort'), 'secret_read', nv)
    refused(bash('env; ls'), 'secret_read', nv)
    refused(bash('env && ls'), 'secret_read', nv)
    refused(bash('printenv API_KEY'), 'secret_read', nv)
    refused(bash('printenv GITHUB_TOKEN'), 'secret_read', nv)
    refused(bash('echo $API_KEY'), 'secret_read', nv)
    refused(bash('echo "token=${AUTH_TOKEN}"'), 'secret_read', nv)
    refused(bash('echo $DB_PASSWORD'), 'secret_read', nv)
    allowed(bash('env FOO=1 cmd'))
    allowed(bash('grep -c KEY .env'))
    allowed(bash('test -n "$API_KEY"'))
    allowed(bash('[ -z "$TOKEN" ]'))
    allowed(bash('printenv HOME'))
    allowed(bash('echo $HOME'))
    refused(tool('mcp__plugin_context-mode_context-mode__ctx_execute',
                 code='cat .env'), 'secret_read', nv)
    allowed(bash('cat .env'), {'tool_rules': {'off': ['secret_read']}})

    # ---- 3 installed_copy
    ic = ('fix templates/harness', './hx harness-bug')
    hx = os.path.join(ROOT, '.claude', 'harness', 'x.py')
    for name in ('Edit', 'Write', 'MultiEdit', 'NotebookEdit'):
        refused(tool(name, file_path=hx), 'installed_copy', *ic)
    refused(tool('Edit', file_path='.claude/harness/x.py'), 'installed_copy', *ic)
    refused(tool('Write', file_path='.claude/harness/sub/new.py'),
            'installed_copy', *ic)
    allowed(tool('Write', file_path='.claude/harness/state/a.json'))
    allowed(tool('Write', file_path=os.path.join(ROOT, '.claude', 'harness',
                                                 'state', 'b', 'c.json')))
    allowed(tool('Write', file_path='.claude/harness/config.json'))
    allowed(tool('Edit', file_path='templates/harness/x.py'))
    allowed(tool('Edit', file_path='/elsewhere/.claude/harness/x.py'))
    refused(bash('sed -i s/a/b/ .claude/harness/x.py'), 'installed_copy', *ic)
    refused(bash('perl -pi -e "s/a/b/" .claude/harness/x.py'),
            'installed_copy', *ic)
    refused(bash('echo hi > .claude/harness/x.py'), 'installed_copy', *ic)
    refused(bash('echo hi >> ' + hx), 'installed_copy', *ic)
    refused(bash('echo hi >.claude/harness/x.py'), 'installed_copy', *ic)
    refused(bash('echo hi | tee .claude/harness/x.py'), 'installed_copy', *ic)
    refused(bash('echo hi | tee -a .claude/harness/x.py'), 'installed_copy', *ic)
    refused(bash('cp new.py .claude/harness/x.py'), 'installed_copy', *ic)
    refused(bash('mv new.py .claude/harness/x.py'), 'installed_copy', *ic)
    refused(bash('install -m 644 new.py .claude/harness/x.py'),
            'installed_copy', *ic)
    refused(bash('rm .claude/harness/x.py'), 'installed_copy', *ic)
    refused(bash('rm -f a.txt .claude/harness/x.py'), 'installed_copy', *ic)
    allowed(bash('cat .claude/harness/x.py'))
    allowed(bash('grep -n foo .claude/harness/x.py'))
    allowed(bash('sed -n 1,5p .claude/harness/x.py'))
    allowed(bash('python3 .claude/harness/x.py'))
    allowed(bash('cp .claude/harness/x.py /tmp/y.py'))
    allowed(bash('echo hi > .claude/harness/state/a.json'))
    allowed(bash('rm .claude/harness/state/a.json'))
    allowed(bash('sed -i s/a/b/ src/x.py'))
    # 2026-11-24: a $VAR redirect target is expanded, not read as a relative path
    hcwd = os.path.join(ROOT, '.claude', 'harness')
    allowed(bash('cd %s; S=/tmp/sp; echo x > $S/out.json 2> "$S"/err.log' % ROOT, cwd=hcwd))
    allowed(bash('echo x > ${UNSET_VAR_X}/a', cwd=hcwd))
    refused(bash('H=.claude/harness; echo x > $H/x.py'), 'installed_copy', *ic)
    refused(bash('H=.claude/harness; rm ${H}/x.py'), 'installed_copy', *ic)
    refused(tool('mcp__plugin_context-mode_context-mode__ctx_execute',
                 code='rm .claude/harness/x.py'), 'installed_copy', *ic)
    allowed(tool('Edit', file_path=hx), {'tool_rules': {'off': ['installed_copy']}})

    # ---- 4 resume_append_only
    ao = 'append-only'
    refused(tool('Edit', file_path=resume, old_string='first block',
                 new_string='x'), 'resume_append_only', ao)
    refused(tool('Edit', file_path='docs/RESUME.md', old_string='# Resume',
                 new_string='x'), 'resume_append_only', ao)
    allowed(tool('Edit', file_path=resume, old_string='second block',
                 new_string='x'))
    allowed(tool('Edit', file_path=resume, old_string='## CP2\nsecond',
                 new_string='x'))
    allowed(tool('Edit', file_path=resume, old_string='not in the file',
                 new_string='x'))
    allowed(tool('Edit', file_path=os.path.join(ROOT, 'docs', 'OTHER.md'),
                 old_string='first block', new_string='x'))
    refused(tool('Write', file_path=resume, content='new'),
            'resume_append_only', ao)
    refused(tool('Write', file_path='docs/RESUME.md', content='new'),
            'resume_append_only', ao)
    allowed(tool('Write', file_path='docs/NEW.md', content='new'))
    refused(bash('sed -i s/a/b/ docs/RESUME.md'), 'resume_append_only', ao)
    refused(bash('perl -pi -e "s/a/b/" docs/RESUME.md'), 'resume_append_only', ao)
    refused(bash('echo x > docs/RESUME.md'), 'resume_append_only', ao)
    refused(bash('echo x >docs/RESUME.md'), 'resume_append_only', ao)
    allowed(bash('echo x >> docs/RESUME.md'))
    allowed(bash('cat docs/RESUME.md'))
    allowed(bash('echo x > docs/OTHER.md'))
    cfg = {'resume': 'notes/R.md'}
    refused(tool('Edit', file_path=custom, old_string='first block',
                 new_string='x'), 'resume_append_only', ao, config=cfg)
    refused(tool('Write', file_path='notes/R.md', content='n'),
            'resume_append_only', ao, config=cfg)
    refused(bash('echo x > notes/R.md'), 'resume_append_only', ao, config=cfg)
    allowed(tool('Edit', file_path=custom, old_string='second block',
                 new_string='x'), cfg)
    allowed(tool('Write', file_path='docs/RESUME.md', content='n'), cfg)
    allowed(tool('Edit', file_path=resume, old_string='first block',
                 new_string='x'), cfg)
    allowed(tool('Write', file_path=resume, content='n'),
            {'tool_rules': {'off': ['resume_append_only']}})

    # ---- 5 bare_console
    bc = './hx console --check'
    refused(bash('./hx console'), 'bare_console', bc)
    refused(bash('hx console'), 'bare_console', bc)
    refused(bash('python3 .claude/harness/harness.py console'),
            'bare_console', bc)
    refused(bash('./hx console --verbose'), 'bare_console', bc)
    refused(bash('./hx console; ./hx status --check'), 'bare_console', bc)
    refused(bash('./hx console | cat'), 'bare_console', bc)
    refused(bash('./hx console && ./hx console --check'), 'bare_console', bc)
    allowed(bash('./hx console --check'))
    allowed(bash('./hx console --verbose --check'))
    allowed(bash('./hx console update'))
    allowed(bash('./hx console view route'))
    allowed(bash('./hx console shot /tmp/x.png --view colab'))
    allowed(bash('./hx console --help'))
    allowed(bash('./hx console -h'))
    allowed(bash('./hx status'))
    allowed(bash('./hx console --check; ./hx console update && ls'))
    refused(tool('mcp__plugin_context-mode_context-mode__ctx_execute',
                 code='./hx console'), 'bare_console', bc)
    allowed(bash('./hx console'), {'tool_rules': {'off': ['bare_console']}})

    # ---- 6 discard_work
    dw = ('uncommitted work', 'ask the owner')
    cmds = ['git reset --hard', 'git reset --hard HEAD~1',
            'git checkout -- foo.py', 'git checkout .', 'git checkout -f',
            'git restore foo.py', 'git clean -f', 'git clean -fd',
            'git clean -xfd', 'git clean --force', 'git stash drop',
            'git stash clear', 'git switch -f main',
            'git switch --discard-changes main', 'git -C sub reset --hard',
            'ls && git reset --hard', 'sudo git reset --hard']
    tool_rules.git_status_porcelain = fake_dirty
    for c in cmds:
        refused(bash(c), 'discard_work', *dw)
    tool_rules.git_status_porcelain = fake_clean
    for c in cmds:
        allowed(bash(c))
    tool_rules.git_status_porcelain = fake_boom
    refused(bash('git reset --hard'), 'discard_work', *dw)
    refused(bash('git clean -fd'), 'discard_work', *dw)
    tool_rules.git_status_porcelain = fake_dirty
    for c in ('git status', 'git checkout main', 'git checkout -b topic',
              'git restore --staged foo.py', 'git clean -n', 'git stash',
              'git stash pop', 'git reset --soft HEAD~1', 'git reset HEAD foo',
              'git switch main', 'git diff', 'git commit -m "git reset --hard"'):
        allowed(bash(c))
    tool_rules.git_status_porcelain = fake_clean
    allowed(bash('git reset --hard', cwd='/some/where'))
    assert GIT_CALLS[-1] == '/some/where', GIT_CALLS[-1]
    tool_rules.git_status_porcelain = fake_dirty
    refused(bash('git reset --hard', cwd='/some/where'), 'discard_work', *dw)
    assert GIT_CALLS[-1] == '/some/where', GIT_CALLS[-1]
    refused(bash('git reset --hard'), 'discard_work', *dw)
    assert GIT_CALLS[-1] == ROOT, GIT_CALLS[-1]
    refused(tool('mcp__plugin_context-mode_context-mode__ctx_execute',
                 code='git reset --hard'), 'discard_work', *dw)
    allowed(bash('git reset --hard'), {'tool_rules': {'off': ['discard_work']}})

    # ---- 7 new_dependency
    nd = ('No new dependencies without asking', '! <command>')
    for c in ('pip install requests', 'pip3 install requests',
              'python3 -m pip install requests', 'uv add requests',
              'uv pip install requests', 'npm install left-pad',
              'npm i left-pad', 'npm add left-pad', 'yarn add left-pad',
              'pnpm add left-pad', 'cargo add serde', 'cargo install ripgrep',
              'gem install rails', 'go get example.com/x', 'apt install jq',
              'apt-get install jq', 'brew install jq',
              'sudo pip install requests', 'sudo apt-get install -y jq',
              'pip install --upgrade requests', 'npm install -g left-pad',
              'cd x && pip install requests==2.0', 'pip install -r r.txt requests'):
        refused(bash(c), 'new_dependency', *nd)
    for c in ('pip install -r requirements.txt', 'pip install -e .',
              'npm install', 'npm ci', 'npm install --no-save',
              'pip list', 'npm run build', 'sudo apt-get update',
              'pip install --upgrade', 'uv pip install -r requirements.txt',
              'ls'):
        allowed(bash(c))
    refused(tool('mcp__plugin_context-mode_context-mode__ctx_execute',
                 code='pip install requests'), 'new_dependency', *nd)
    allowed(bash('pip install requests'),
            {'tool_rules': {'off': ['new_dependency']}})

    # ---- 8 generated_file
    gf = './hx graph'
    for name in ('Edit', 'Write', 'MultiEdit'):
        refused(tool(name, file_path=os.path.join(ROOT, 'graphify-out', 'g.json')),
                'generated_file', gf)
    refused(tool('Write', file_path='graphify-out/sub/GRAPH_REPORT.md'),
            'generated_file', gf)
    allowed(tool('Write', file_path='graphify-out-notes/a.md'))
    allowed(tool('Write', file_path='src/graphify-out/a.md'))
    allowed(tool('Edit', file_path='src/main.py'))
    allowed(tool('Read', file_path='graphify-out/g.json'))
    allowed(tool('Write', file_path='graphify-out/g.json'),
            {'tool_rules': {'off': ['generated_file']}})

    # ---- 9 web_route
    refused(tool('WebFetch', url='https://x.test', prompt='p'), 'web_route',
            './hx route web', 'DIRECT WEB: <why>', 'https://x.test')
    refused(tool('WebSearch', query='q'), 'web_route', '--search')
    refused(tool('Agent', subagent_type='web-fetch', prompt='x'), 'web_route')
    allowed(tool('WebFetch', url='u',
                 prompt='x\nDIRECT WEB: login page needs my session'))
    allowed(tool('WebSearch', query='q DIRECT WEB: search is down'))
    refused(tool('WebFetch', url='u', prompt='DIRECT WEB: ab'), 'web_route')
    allowed(tool('WebFetch', url='u', prompt='p'),
            {'tool_rules': {'off': ['web_route']}})

    # ---- general behaviour
    allowed(bash('ls -la'))
    allowed(bash('git status'))
    allowed(tool('Read', file_path='/proj/src/a.py'))
    allowed({'tool_name': 'Bash'})
    allowed({'tool_name': 'Bash', 'tool_input': 'not a dict'})
    allowed({'tool_name': 'Bash', 'tool_input': {'command': None}})
    allowed({})
    allowed(bash('ls'), None)
    allowed(bash('ls'), {})
    # off list with several names, and an absent / odd tool_rules value
    allowed(bash('pip install requests'),
            {'tool_rules': {'off': ['bare_console', 'new_dependency']}})
    refused(bash('pip install requests'), 'new_dependency',
            config={'tool_rules': {'off': ['bare_console']}})
    refused(bash('pip install requests'), 'new_dependency',
            config={'tool_rules': 'oops'})
    # first refusal wins, in RULES order
    refused(bash('cat .env && pip install requests'), 'secret_read')
    refused(bash('pip install requests; ./hx console'), 'bare_console')

    # a rule that raises means allowed; check continues with the next rule
    saved = list(tool_rules.RULES)

    def boom(payload, root, config):
        raise ValueError('boom')

    try:
        tool_rules.RULES[0] = ('agent_tier', boom)
        allowed(tool('Agent', subagent_type='worker', prompt='x'))
        refused(bash('pip install requests'), 'new_dependency')
        tool_rules.RULES[:] = [('boom', boom)]
        allowed(bash('ls'))
    finally:
        tool_rules.RULES[:] = saved
    assert [n for n, _ in tool_rules.RULES] == [
        'agent_tier', 'secret_read', 'installed_copy', 'resume_append_only',
        'bare_console', 'discard_work', 'new_dependency', 'generated_file',
        'web_route']
    refused(tool('Agent', subagent_type='worker', prompt='x'), 'agent_tier')
    # Heredoc bodies are data (CP206): a note naming ./hx console must not be refused.
    allowed(bash("cat >> docs/RESUME.md <<'EOF'\n- bare ./hx console denied.\nEOF\nls"))
    allowed(bash('cat > /tmp/x <<EOF\npip install requests\nEOF'))
    refused(bash('cat > /tmp/x <<EOF\nnote\nEOF\n./hx console'), 'bare_console')
    refused(bash('cat <<< "$x"; ./hx console'), 'bare_console')


if __name__ == '__main__':
    main()
    sys.exit(0)
