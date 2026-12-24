import argparse
import logging
import os
import sys

from dotenv import load_dotenv

from gmail_assist.gmail.auth import AuthRequired, get_credentials, get_service

# sysexits.h EX_CONFIG. The systemd unit won't restart on it: restarting
# can't fix a missing sign-in.
EXIT_AUTH = 78


def labels() -> None:
    service = get_service('read')

    profile = service.users().getProfile(userId='me').execute()
    print(f"Signed in as {profile['emailAddress']}")

    results = service.users().labels().list(userId='me').execute()
    labels = results.get('labels', [])

    if not labels:
        print('No labels found.')
    else:
        print('Labels:')
        for label in labels:
            print(f"- {label['name']}")


def login(args: argparse.Namespace) -> None:
    if args.access == 'ofw':
        return login_ofw()
    if args.access == 'bank':
        return login_bank()
    get_credentials(args.access, interactive=True)
    print(f'Signed in: {args.access} access is ready.')


def login_bank() -> None:
    """Connect bank accounts with a SimpleFIN setup token, and read them."""
    from getpass import getpass
    from gmail_assist import bank
    from gmail_assist.store import Store

    if not sys.stdin.isatty():
        sys.exit('gmail-assist: run this in a terminal, so the token can be typed unseen')
    print('Get a setup token at https://bridge.simplefin.org/simplefin/create (it works once).')
    with Store() as store:
        account = store.account()
        if account is None:
            sys.exit('gmail-assist: run `gmail-assist sync` first')
        try:
            bank.connect(getpass('Setup token (not shown): '))
            print('Connected. Reading your accounts, which can take a minute...')
            bank.sync(store, account)
        except bank.BankError as err:
            sys.exit(f'gmail-assist: {err}')
        status = bank.status(store, account)
        for a in status['accounts']:
            print(f"  {a['bank']}: {a['name']}")
        for m in status['messages']:
            print(f'  SimpleFIN says: {m}')


def login_ofw() -> None:
    from getpass import getpass

    from gmail_assist import ofw
    from gmail_assist.store import Store

    if not sys.stdin.isatty():
        sys.exit('gmail-assist: run this in a terminal, so the password can be typed unseen')
    username = input('OurFamilyWizard username: ').strip()
    try:
        ofw.connect(username, getpass('Password (not shown): '))
        print('Signed in to OurFamilyWizard.')
        with Store() as store:
            if (account := store.account()) is None:
                return
            ofw.sync(store, account)
            data = store.ofw_calendar(account).data
            print(f"Synced {len(data['events'])} events and {len(data['custody'])} custody periods.")
            people = ofw.parents(data)
            for n, p in enumerate(people, 1):
                print(f"  {n}. {p['name']}")
            pick = input('Which one is you? (number, or Enter to choose later in Settings) ').strip() if people else ''
            if pick.isdigit() and 1 <= int(pick) <= len(people):
                store.set_setting(account, 'ofw_me', str(people[int(pick) - 1]['id']))
    except ofw.OfwError as err:
        sys.exit(f'gmail-assist: {err}')


def sync(args: argparse.Namespace) -> None:
    from gmail_assist.store import Store
    from gmail_assist.sync import sync

    with Store(args.db) as store:
        n = sync(get_service('read'), store, full=args.full, query=args.query, limit=args.limit)
        print(f'Synced {n} new messages. Queue: {store.counts()}')


def serve(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    from gmail_assist.watch import serve

    if not args.topic or not args.audience:
        parser.error('serve needs --topic and --audience (or GMAIL_ASSIST_TOPIC / GMAIL_ASSIST_PUSH_AUDIENCE)')
    try:
        service = get_service('read')
    except AuthRequired:
        if not args.dashboard_port:
            raise
        service = _signin_from_dashboard(args)
    serve(service, args.topic, args.audience, args.service_account,
          host=args.host, port=args.port, path=args.path, db=args.db,
          triage=not args.no_triage, workers=args.workers, dashboard_port=args.dashboard_port)


def _signin_from_dashboard(args: argparse.Namespace):
    """Gmail sign-in is missing at startup: run just the dashboard until
    you sign in there, then hand back a Gmail client so serve can start."""
    from gmail_assist import dashboard
    from gmail_assist.store import Store
    from gmail_assist.watch import wait_for_gmail

    with Store(args.db) as store:
        account = store.account()
    if account is None:
        raise AuthRequired('read')   # never signed in: the first time needs a terminal
    server = dashboard.start(account, args.db, port=args.dashboard_port)
    try:
        return wait_for_gmail()
    finally:
        server.shutdown()
        server.server_close()


def dashboard_cmd(args: argparse.Namespace) -> None:
    import threading

    from gmail_assist import dashboard

    service = get_service('read')
    account = service.users().getProfile(userId='me').execute()['emailAddress']
    dashboard.start(account, args.db, port=args.port)
    print(f'Dashboard on http://127.0.0.1:{args.port} (Ctrl-C to stop)')
    threading.Event().wait()


def backup_cmd(args: argparse.Namespace) -> None:
    from pathlib import Path

    from gmail_assist import backup
    from gmail_assist.store import Store

    with Store(args.db) as store:
        account = store.account()
        if account is None:
            sys.exit('gmail-assist: there is nothing to back up yet')
        try:
            out = backup.record(store, account, Path(args.to).expanduser(), args.same_drive)
        except (backup.BackupError, OSError) as err:
            sys.exit(f'gmail-assist: no backup was made: {err}')
    print(f'Backed up to {out} ({out.stat().st_size / 1e6:.0f} MB)')


def process(args: argparse.Namespace) -> None:
    from gmail_assist.agent.run import process
    from gmail_assist.store import Store

    service = get_service('read')
    with Store(args.db) as store:
        if not args.all:
            counts = process(service, store, limit=args.limit, kind=args.kind, workers=args.workers)
            print(f'Processed: {counts}. Queue: {store.counts()}')
            return
        # The backlog: newest first, in batches, labelling Gmail as it goes
        # (serve only applies after a sync). Safe to stop and rerun: an
        # interrupted batch is requeued after an hour.
        from gmail_assist import apply

        account = service.users().getProfile(userId='me').execute()['emailAddress']
        total = {'done': 0, 'failed': 0}
        while True:
            counts = process(service, store, limit=args.limit, kind=args.kind,
                             workers=args.workers, newest_first=True)
            if not sum(counts.values()):
                break
            total = {k: total[k] + counts[k] for k in total}
            if not counts['done']:
                print('a whole batch failed (is the model server up?); stopping', file=sys.stderr)
                break
            try:
                labelled = apply.apply_decisions(store, account)
            except AuthRequired:
                labelled = 0   # labels go on once serve has change access
            print(f'{total} so far, {labelled} labelled in Gmail, '
                  f'{store.pending_count(account)} left', flush=True)
        print(f'Processed: {total}. Queue: {store.counts()}')


def eval_cmd(args: argparse.Namespace) -> None:
    from gmail_assist.agent import evaluate

    service = get_service('read')
    if args.step == 'fetch':
        counts = evaluate.fetch(service, per_label=args.per_label)
        print(f'Stored {sum(counts.values())} reference emails in {evaluate.eval_dir()}')
    elif args.step == 'score':
        summary = evaluate.score(service, workers=args.workers)
        for key, value in summary.items():
            print(f'{key:22s} {value:.1%}' if isinstance(value, float) else f'{key:22s} {value}')
    elif args.step == 'reference':
        path = evaluate.reference(service, workers=args.workers, relabel=args.relabel)
        print(f'Reference labels: {path}')


def setup_logging(verbose: bool) -> None:
    console_level = logging.INFO if verbose else logging.WARNING
    logging.basicConfig(level=console_level,
                        format='%(asctime)s %(levelname)s %(name)s: %(message)s', datefmt='%H:%M:%S')
    for handler in logging.getLogger().handlers:
        handler.setLevel(console_level)
    # Per-request lines from the HTTP clients drown out everything else.
    for noisy in ('httpx', 'httpx2', 'httpcore', 'googleapiclient'):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # The graph trace is already formatted as a readable tree: print it bare.
    trace = logging.getLogger('gmail_assist.agent.trace')
    trace.setLevel(logging.INFO if verbose else logging.WARNING)
    if not trace.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter('%(message)s'))
        trace.addHandler(handler)
    trace.propagate = False


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(prog='gmail-assist')
    parser.add_argument('-v', '--verbose', action='store_true')
    sub = parser.add_subparsers(dest='command')
    sub.add_parser('labels', help='list Gmail labels')
    p = sub.add_parser('login', help='sign in to Google for one grant (opens a browser), or to OurFamilyWizard')
    p.add_argument('access', choices=['read', 'modify', 'calendar', 'ofw', 'bank'],
                   help='read: Gmail read-only; modify: change Gmail; calendar: add calendar events; '
                        'ofw: your OurFamilyWizard calendar; bank: bank transactions, through SimpleFIN')
    p = sub.add_parser('sync', help='pull new mail into the local store')
    p.add_argument('--full', action='store_true', help='ignore the saved cursor and resync the window')
    p.add_argument('--query', default='newer_than:90d', help='Gmail search for full syncs')
    p.add_argument('--limit', type=int, help='max messages for a full sync')
    p.add_argument('--db', help='store path (default: ~/.local/share/gmail_assist/store.db)')
    p = sub.add_parser('serve', help='receive Gmail push notifications and sync on each one')
    p.add_argument('--topic', default=os.environ.get('GMAIL_ASSIST_TOPIC'),
                   help='Pub/Sub topic Gmail publishes to (projects/<p>/topics/<t>)')
    p.add_argument('--audience', default=os.environ.get('GMAIL_ASSIST_PUSH_AUDIENCE'),
                   help="the subscription's push auth audience (defaults to the push endpoint URL)")
    p.add_argument('--service-account', default=os.environ.get('GMAIL_ASSIST_PUSH_SA'),
                   help='only accept pushes signed as this service account')
    p.add_argument('--host', default='127.0.0.1', help='bind address; the tunnel connects here')
    p.add_argument('--port', type=int, default=8080)
    p.add_argument('--path', default='/gmail/push')
    p.add_argument('--no-triage', action='store_true',
                   help="only sync; don't run new mail through the triage graph")
    p.add_argument('--workers', type=int, default=4,
                   help='messages triaged in parallel (default 4); match llama-server -np')
    p.add_argument('--dashboard-port', type=int, default=8090,
                   help='serve the dashboard on 127.0.0.1 at this port (default 8090; 0 = off)')
    p.add_argument('--db', help='store path (default: ~/.local/share/gmail_assist/store.db)')
    p = sub.add_parser('dashboard', help='serve only the dashboard (serve already includes it)')
    p.add_argument('--port', type=int, default=8090)
    p.add_argument('--db', help='store path (default: ~/.local/share/gmail_assist/store.db)')
    p = sub.add_parser('backup', help='back up the store and the journal\'s files (a systemd timer does this nightly)')
    p.add_argument('--to', required=True, help='folder to put it in, on another drive')
    p.add_argument('--same-drive', action='store_true', help='allow a folder on the same drive as the data')
    p.add_argument('--db', help='store path (default: ~/.local/share/gmail_assist/store.db)')
    p = sub.add_parser('process', help='run pending messages through the triage graph')
    p.add_argument('--limit', type=int, default=20, help='messages per batch')
    p.add_argument('--all', action='store_true',
                   help='work through the whole queue, newest first, applying labels after each batch')
    p.add_argument('--kind', choices=['personal', 'bulk'])
    p.add_argument('--workers', type=int, default=4,
                   help='messages processed in parallel (default 4); match llama-server -np')
    p.add_argument('--db', help='store path (default: ~/.local/share/gmail_assist/store.db)')
    p = sub.add_parser('eval', help='build and score the triage reference set')
    p.add_argument('step', choices=['fetch', 'reference', 'score'],
                   help='fetch: copy labelled emails into the eval store; '
                        'reference: label them with Claude Opus; '
                        'score: measure the local model against the reference')
    p.add_argument('--per-label', type=int, default=25)
    p.add_argument('--relabel', action='append', metavar='LABEL',
                   help='reference: redo emails currently referenced as LABEL (repeatable)')
    p.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()

    setup_logging(args.verbose)
    try:
        run_command(args, parser)
    except AuthRequired as err:
        print(f'gmail-assist: {err}', file=sys.stderr)
        sys.exit(EXIT_AUTH)


def run_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    if args.command == 'login':
        login(args)
    elif args.command == 'sync':
        sync(args)
    elif args.command == 'serve':
        serve(args, parser)
    elif args.command == 'process':
        process(args)
    elif args.command == 'eval':
        eval_cmd(args)
    elif args.command == 'backup':
        backup_cmd(args)
    elif args.command == 'dashboard':
        dashboard_cmd(args)
    else:
        labels()
