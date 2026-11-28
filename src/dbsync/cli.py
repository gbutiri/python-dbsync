"""dbsync command line."""
import argparse
import logging
import os
import sys

from . import config as cfgmod
from . import gitops

EXIT_OK, EXIT_ERR, EXIT_CONFLICT = 0, 1, 2


def setup_logging():
    os.makedirs(cfgmod.DATA_DIR, exist_ok=True)
    logging.basicConfig(filename=cfgmod.LOG_PATH, level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")


def make_sync(cfg, out=print):
    from .api import DropboxAPI
    from .sync import FolderSync
    api = DropboxAPI(cfg.roots, cfg.secrets_file)
    return FolderSync(cfg.folders[0], api, cfg.roots, cfg.extra_ignore, out=out,
                      propagate_local_deletes=cfg.propagate_local_deletes,
                      max_deletes=cfg.max_deletes, settle_seconds=cfg.settle_seconds,
                      hot_upload_interval=cfg.hot_upload_interval,
                      local_wins=cfg.local_wins, push_only=cfg.push_only)


def print_report(rep, title):
    print(f"== {title}")
    for label, items in (("downloaded", rep.downloaded), ("uploaded", rep.uploaded),
                         ("pending", rep.pending)):
        for i in items:
            print(f"  {label}: {i}")
    for r in rep.remote_deleted:
        print(f"  deleted locally (deleted in Dropbox): {r}")
    for a, b in rep.moved_local:
        print(f"  renamed locally (renamed in Dropbox): {a} -> {b}")
    for r in rep.deleted_remote:
        print(f"  deleted in Dropbox (recoverable there): {r}")
    for a, b in rep.moved_remote:
        print(f"  moved in Dropbox: {a} -> {b}")
    for r in rep.local_deleted:
        print(f"  local deletion NOT pushed: {r}")
    for r in rep.delete_conflicts:
        print(f"  CONFLICT (deleted in Dropbox, changed locally; kept): {r}")
    for a, b in rep.kept_remote:
        print(f"  PROTECTED (Dropbox change not applied, local kept): {a}" + (f"; Dropbox copy at {b}" if b else ""))
    for m in rep.messages:
        print(f"  note: {m}")
    for r in rep.rev_conflicts:
        print(f"  CONFLICT (remote changed, not overwritten): {r}")
    if rep.conflicts:
        print("  MERGE CONFLICT on main (merge state left in place). Files:")
        for r in rep.conflicts:
            print(f"    {r}")
        print("  Resolve in the folder, `git add` + `git commit`, then run dbsync push.")
    if rep.error:
        print(f"  ERROR: {rep.error}")
    if not (rep.changed_anything or rep.has_conflict or rep.pending or rep.error
            or rep.local_deleted):
        print("  up to date")


def code_for(rep):
    if rep.has_conflict:
        return EXIT_CONFLICT
    return EXIT_ERR if rep.error else EXIT_OK


def init_refusal(path):
    return (f"ERROR: no config at {path}. Nothing was written or synced.\n"
            f"Write that file first (a copy of config/example.toml) with your own folder in place\n"
            f"of every CHANGE-ME:\n\n{cfgmod.FOLDER_HELP}\n"
            f"Then run dbsync init again.")


def cmd_init(args):
    # with no
    # config, refuse; write nothing, sync nothing; say which file to write and what goes in it.
    if not os.path.exists(args.config):
        print(init_refusal(args.config), file=sys.stderr)
        return EXIT_ERR
    print(f"config: {args.config}")
    cfg = cfgmod.load(args.config)
    s = make_sync(cfg)
    s.setup()
    print(f"repo: {s.f.local} (branches main, dropbox); state: {s.f.state_path}")
    rep = s.pull()
    print_report(rep, f"initial pull {s.f.remote} -> {s.f.local}")
    return code_for(rep)


def cmd_pull(args):
    s = make_sync(cfgmod.load(args.config))
    s.setup()
    rep = s.pull(dry_run=args.dry_run)
    print_report(rep, "pull" + (" (dry run)" if args.dry_run else ""))
    return code_for(rep)


def cmd_push(args):
    s = make_sync(cfgmod.load(args.config))
    s.setup()
    rep = s.push(dry_run=args.dry_run, allow_mass_delete=args.allow_mass_delete)
    print_report(rep, "push" + (" (dry run)" if args.dry_run else ""))
    return code_for(rep)


def cmd_auth(args):
    # see auth.py.
    from . import auth
    path = args.secrets
    if not path:
        try:
            path = cfgmod.load(args.config).secrets_file
        except Exception:
            path = "~/.config/secrets/api.env"
    return auth.run(path)


def cmd_status(args):
    cfg = cfgmod.load(args.config)
    s = make_sync(cfg)
    f = s.f
    print(f"folder: {f.id}  remote {f.remote}  <->  local {f.local}")
    print(f"state: {f.state_path}  log: {cfgmod.LOG_PATH}")
    print(f"last sync: {s.state.get_meta('last_sync', 'never')}")
    if gitops.is_repo(f.local):
        print(f"branch: {gitops.current_branch(f.local)}; dropbox merged into main: "
              f"{gitops.is_ancestor(f.local, 'dropbox', 'main')}")
    rep = s.status()
    print_report(rep, "status")
    return code_for(rep)


def cmd_watch(args):
    cfg = cfgmod.load(args.config)
    s = make_sync(cfg)
    s.setup()
    print(f"watching {s.f.remote} (longpoll {cfg.longpoll_timeout}s, fallback {cfg.fallback_poll}s); Ctrl-C to stop")
    sys.stdout.flush()

    def on_report(rep):
        if rep.downloaded or rep.conflicts or rep.error:
            print_report(rep, "pull")
            sys.stdout.flush()
    s.watch(cfg.longpoll_timeout, cfg.fallback_poll, on_report)
    return EXIT_OK


def cmd_daemon(args):
    from . import plat
    from .daemon import Daemon
    cfg = cfgmod.load(args.config)
    log = logging.getLogger("dbsync")
    s = make_sync(cfg, out=log.info)
    d = Daemon(cfg, s, s.api.longpoll_client(), cfgmod.STATUS_PATH,
               (plat.ControlServer, plat.control_address(cfgmod.DATA_DIR)))
    print(f"dbsync daemon: {s.f.remote} <-> {s.f.local}; status {cfgmod.STATUS_PATH}")
    sys.stdout.flush()
    d.run()
    return EXIT_OK


def cmd_ctl(args):
    import json
    from . import plat
    from .status import effective_state, read_status
    addr = plat.control_address(cfgmod.DATA_DIR)
    if args.action == "status":
        st = read_status(cfgmod.STATUS_PATH)
        state = effective_state(st, plat.pid_alive)
        print(f"state: {state}")
        if st:
            print(json.dumps(st, indent=1, sort_keys=True))
        return EXIT_OK if state != "stopped" else EXIT_ERR
    try:
        r = plat.send_command(addr, args.action)
    except OSError as e:
        print(f"ERROR: daemon not reachable at {addr} ({type(e).__name__}); "
              f"is it running? {plat.service_hint()}", file=sys.stderr)
        return EXIT_ERR
    print("ok" if r.get("ok") else f"ERROR: {r.get('error')}")
    return EXIT_OK if r.get("ok") else EXIT_ERR


def cmd_tray(args):
    try:
        if not sys.platform.startswith("win"):   # Windows tray is pystray, no gi
            import gi  # noqa: F401
    except ImportError:
        # The venv has no PyGObject: run the tray with the system python (it only needs stdlib +
        # gi; the Dropbox SDK is not used by the tray).
        syspy = "/usr/bin/python3"
        in_venv = sys.prefix != sys.base_prefix
        if not in_venv or not os.path.exists(syspy):
            print("ERROR: PyGObject missing: sudo apt install python3-gi "
                  "gir1.2-ayatanaappindicator3-0.1", file=sys.stderr)
            return EXIT_ERR
        env = dict(os.environ)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        os.execve(syspy, [syspy, "-m", "dbsync", "--config", args.config, "tray"], env)
    from . import plat
    if plat.single_instance(os.path.join(cfgmod.DATA_DIR, "tray.lock")) is None:
        print("dbsync tray is already running")
        return EXIT_OK
    cfg = cfgmod.load(args.config)
    return plat.run_tray(cfgmod.STATUS_PATH, plat.control_address(cfgmod.DATA_DIR),
                    cfg.folders[0].local, cfgmod.LOG_PATH)


def main(argv=None):
    # Under pythonw.exe (Windows, no console: the logon tasks) stdout and stderr are None and
    # the first print or flush crashed the daemon.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    p = argparse.ArgumentParser(prog="dbsync", description="Selective Dropbox folder sync")
    p.add_argument("--config", default=cfgmod.CONFIG_PATH)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init").set_defaults(fn=cmd_init)
    sp = sub.add_parser("auth", help="get a Dropbox refresh token into the secrets file (never printed)")
    sp.add_argument("--secrets", help="the .env file to write (default: secrets_file from the config, "
                    "or ~/.config/secrets/api.env)")
    sp.set_defaults(fn=cmd_auth)
    for name, fn in (("pull", cmd_pull), ("push", cmd_push)):
        sp = sub.add_parser(name)
        sp.add_argument("--dry-run", action="store_true")
        if name == "push":
            sp.add_argument("--allow-mass-delete", action="store_true",
                            help="allow more than max_deletes remote deletions in this push")
        sp.set_defaults(fn=fn)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("watch", help="foreground longpoll loop (pull only)").set_defaults(fn=cmd_watch)
    sub.add_parser("daemon", help="background service: watch + auto-push + status/control"
                   ).set_defaults(fn=cmd_daemon)
    sub.add_parser("tray", help="Linux tray icon for the daemon").set_defaults(fn=cmd_tray)
    sp = sub.add_parser("ctl", help="talk to the running daemon")
    sp.add_argument("action", choices=["status", "sync-now", "pause", "resume", "stop"])
    sp.set_defaults(fn=cmd_ctl)
    args = p.parse_args(argv)
    setup_logging()
    try:
        return args.fn(args)
    except KeyboardInterrupt:
        return EXIT_OK
    except Exception as e:
        logging.getLogger("dbsync").exception("command failed")
        if "missing_scope" in repr(e):
            print("ERROR: the Dropbox app token lacks a required scope "
                  f"({getattr(getattr(e, 'error', None), 'get_missing_scope', lambda: None)() or e}). "
                  "Enable it in the Dropbox App Console (Permissions) and create a new refresh token.",
                  file=sys.stderr)
            return EXIT_ERR
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_ERR


if __name__ == "__main__":
    sys.exit(main())
