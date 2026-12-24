#!/usr/bin/env python3
"""Command-line interface for the machine-wide ticket store."""
import argparse
import datetime
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tickets  # noqa: E402


LIST_COLUMNS = ('id', 'kind', 'status', 'project', 'age', 'title')


def _project_root():
    return os.environ['HX_PROJECT_DIR'] if 'HX_PROJECT_DIR' in os.environ else os.getcwd()


def _project_name():
    return os.path.basename(os.path.abspath(_project_root()))


def _current_path():
    return os.path.join(_project_root(), '.claude', 'harness', 'state', 'tickets', 'current')


def _age(timestamp, now):
    try:
        created = datetime.datetime.strptime(timestamp, '%Y-%m-%dT%H:%M:%S.%fZ')
    except (TypeError, ValueError):
        return ''
    elapsed = now - created.replace(tzinfo=datetime.timezone.utc)
    minutes = max(0, int(elapsed.total_seconds() // 60))
    if minutes < 60:
        return f'{minutes}m'
    if minutes < 1440:
        return f'{minutes // 60}h'
    return f'{minutes // 1440}d'


def _list(args):
    filters = {'kind': args.kind, 'status': args.status, 'project': args.project}
    now = datetime.datetime.now(datetime.timezone.utc)
    rows = []
    for ticket in tickets.list_tickets(filters):
        row = {key: ticket[key] for key in (*LIST_COLUMNS, 'legacy_id') if key != 'age'}
        row['age'] = _age(ticket['created_at'], now)
        rows.append(row)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False))
        return 0
    table = [LIST_COLUMNS]
    table.extend(tuple(' '.join(str(row[key]).splitlines()) for key in LIST_COLUMNS) for row in rows)
    widths = [max(map(len, column)) for column in zip(*table)]
    for cells in table:
        print('  '.join(cell.ljust(width) for cell, width in zip(cells, widths)).rstrip())
    return 0


def _show(args):
    row = tickets.show_ticket(args.id)
    if row is None:
        raise ValueError(f'no such ticket: {args.id}')
    if args.json:
        print(json.dumps(row, ensure_ascii=False))
        return 0
    path = tickets.render_ticket(args.id)
    if path is None:
        print(f"# {row['title']}")
        for key in ('id', 'kind', 'status', 'project', 'created_at', 'legacy_id',
                    'waiting_on', 'note', 'fixed_in', 'links'):
            if row[key]:
                print(f'{key}: {row[key]}')
        if row['detail']:
            print('\n' + row['detail'])
    else:
        with open(path, encoding='utf-8') as rendered:
            print(rendered.read(), end='')
    print('\nTimeline:')
    for entry in row['timeline']:
        data = json.dumps(entry.get('data'), ensure_ascii=False)
        print(f"{entry.get('ts', '')}  {entry.get('type', '')}  {data}")
    return 0


def _add(args):
    print(tickets.new_ticket(args.kind, args.title, args.detail, _project_name()))
    return 0


def _close(args):
    if not tickets.set_status(args.id, args.status, note=args.note):
        raise ValueError(f'could not record status for {args.id}')
    print(f'{args.id} {args.status}')
    return 0


def _use(args):
    tickets.set_current_ticket(_current_path(), args.id)
    return 0


def _import(args):
    inbox = args.inbox if args.inbox is not None else os.path.join(os.getcwd(), 'docs', 'inbox')
    for item in tickets.import_inbox(inbox):
        print(f"{item['id']}  {item['status']}  {item['legacy_id']}")
    return 0


def _event_data(entry):
    data = entry.get('data')
    return data if isinstance(data, dict) else {}


def _supervisor_rows(tickets_list, events):
    timelines = {row['id']: [] for row in tickets_list}
    for entry in events:
        ticket_id = entry.get('ticket')
        if isinstance(ticket_id, str) and ticket_id in timelines:
            timelines[ticket_id].append(entry)
    for row in tickets_list:
        actions = []
        filed = None
        for entry in timelines[row['id']]:
            if filed is None and entry.get('type') == 'filed':
                filed = entry
            else:
                actions.append(entry)
        data = _event_data(filed) if filed is not None else {}
        yield {
            'ticket': row['id'],
            'kind': row['kind'],
            'project': row['project'],
            'request': {
                'title': data.get('title', row['title']),
                'detail': data.get('detail', row['detail']),
            },
            'actions': actions,
            'result': {key: row[key] for key in ('status', 'note', 'fixed_in', 'links')},
        }


def _router_rows(events):
    picks = []
    outcomes = {}
    for entry in events:
        if entry.get('type') != 'route_decision':
            continue
        data = _event_data(entry)
        run_id = data.get('run_id')
        if data.get('phase') == 'outcome':
            if run_id is not None:
                outcomes[run_id] = data.get('outcome', {
                    key: value for key, value in data.items() if key not in ('phase', 'run_id')
                })
        else:
            picks.append(data)
    for data in picks:
        run_id = data.get('run_id')
        yield {
            'run_id': run_id,
            'inputs': data.get('inputs'),
            'pick': data.get('pick'),
            'reason': data.get('reason'),
            'outcome': outcomes.get(run_id),
        }


def _write_jsonl(path, rows):
    with open(path, 'w', encoding='utf-8') as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + '\n')


def _export(args):
    out = args.out if args.out is not None else os.path.join(tickets.store_dir(), 'export')
    os.makedirs(out, exist_ok=True)
    rows = tickets.list_tickets()
    events = tickets.read_events()
    _write_jsonl(os.path.join(out, 'supervisor.jsonl'), _supervisor_rows(rows, events))
    _write_jsonl(os.path.join(out, 'router.jsonl'), _router_rows(events))
    return 0


def _git(*args):
    result = subprocess.run(
        ('git', *args), check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, timeout=30,
    )
    return result.stdout.decode('utf-8', errors='replace')


def _log_commit(_args):
    try:
        sha = _git('rev-parse', '--verify', 'HEAD').rstrip('\n')
        message = _git('show', '-s', '--no-notes', '--no-show-signature', '--format=format:%B', sha)
        names = _git('diff-tree', '--root', '-m', '--first-parent', '--no-commit-id',
                     '-r', '--name-only', '-z', sha)
        files = [name for name in names.split('\0') if name]
        tickets.event('commit', ticket=tickets.get_current_ticket(_current_path()),
                      data={'sha': sha, 'files': files, 'message': message}, project=_project_name())
    except Exception:
        # A best-effort post-commit hook must leave the commit's exit status alone.
        pass
    return 0


def _parser():
    parser = argparse.ArgumentParser(description='Manage tickets and their event log.')
    commands = parser.add_subparsers(dest='command', required=True)

    command = commands.add_parser('list', help='list tickets')
    command.add_argument('--kind')
    command.add_argument('--status')
    command.add_argument('--project')
    command.add_argument('--json', action='store_true')
    command.set_defaults(handler=_list)

    command = commands.add_parser('show', help='show a ticket and its timeline')
    command.add_argument('id', metavar='ID')
    command.add_argument('--json', action='store_true')
    command.set_defaults(handler=_show)

    command = commands.add_parser('add', help='file a ticket')
    command.add_argument('--kind', required=True, choices=sorted(tickets.TICKET_KINDS))
    command.add_argument('title', metavar='TITLE')
    command.add_argument('--detail', default='')
    command.set_defaults(handler=_add)

    command = commands.add_parser('close', help='record a closing status and note')
    command.add_argument('id', metavar='ID')
    command.add_argument('--note', required=True)
    command.add_argument('--status', choices=('fixed', 'closed', 'wontfix'), default='closed')
    command.set_defaults(handler=_close)

    command = commands.add_parser('use', help='set the current ticket for this project')
    command.add_argument('id', metavar='ID')
    command.set_defaults(handler=_use)

    command = commands.add_parser('import', help='import legacy inbox tickets')
    command.add_argument('--inbox', metavar='DIR', help='defaults to docs/inbox under cwd')
    command.set_defaults(handler=_import)

    command = commands.add_parser('export', help='export supervisor chains and router decisions')
    command.add_argument('--jsonl', required=True, action='store_true')
    command.add_argument('--out', metavar='DIR', help='defaults to export under the ticket store')
    command.set_defaults(handler=_export)

    command = commands.add_parser('log-commit', help='record HEAD as a commit event')
    command.set_defaults(handler=_log_commit)
    return parser


def main(argv) -> int:
    parser = _parser()
    if not argv:
        parser.print_usage()
        return 2
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code
    try:
        return args.handler(args)
    except (OSError, ValueError) as exc:
        print(f'ticket: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
