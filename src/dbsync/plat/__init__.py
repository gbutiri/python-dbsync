"""Platform-specific bits live here, behind one small interface:

    CONFIG_DIR                   config folder (posix: ~/.config/dbsync; Windows: %APPDATA%/dbsync)
    DATA_DIR                     state/log/status folder (posix: ~/.local/share/dbsync;
                                 Windows: %LOCALAPPDATA%/dbsync)
    file_lock(path)              exclusive inter-process lock (context manager)
    ControlServer(path, handler) local command channel (daemon side)
    send_command(path, cmd)      local command channel (client side)
    control_address()            default address for the channel
    open_path(path)              open a folder/file in the desktop
    notify(title, body, urgent)  desktop notification
    pid_alive(pid)
    single_instance(lockpath)    process-lifetime lock (None if already running)
    service_hint()               "is it running?" text for messages (posix: systemctl --user status dbsync)
    run_tray(status_path, control_addr, local_folder, log_path)
                                 tray icon main loop (posix: linux_tray.py; win32: windows_tray.py)

Linux/macOS: posix.py. Windows: windows.py with the same names.
The tray module is imported only when run_tray() is called, so the daemon never needs GUI libs.

win32 imports .windows
instead of raising; CONFIG_DIR, DATA_DIR, service_hint and run_tray added to the interface.
"""
import sys

if sys.platform.startswith("win"):
    from .windows import (CONFIG_DIR, DATA_DIR, ControlServer, control_address,  # noqa: F401
                          file_lock, notify, open_path, pid_alive, send_command, service_hint,
                          single_instance)

    def run_tray(status_path, control_addr, local_folder, log_path):
        from .windows_tray import run_tray as _run
        return _run(status_path, control_addr, local_folder, log_path)
else:
    from .posix import (CONFIG_DIR, DATA_DIR, ControlServer, control_address,  # noqa: F401
                        file_lock, notify, open_path, pid_alive, send_command, service_hint,
                        single_instance)

    def run_tray(status_path, control_addr, local_folder, log_path):
        from .linux_tray import run_tray as _run
        return _run(status_path, control_addr, local_folder, log_path)
