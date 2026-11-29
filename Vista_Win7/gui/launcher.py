import ctypes
import os


def native_path(path):
    """Normalize a path from QFileDialog/user input to a Windows path.

    QFileDialog returns forward slashes ("C:/foo bar"). Batch commands like
    attrib can parse "/foo" as a switch, so convert to backslashes.
    """
    return os.path.normpath(path.strip()).replace("/", "\\")


def build_cmd_params(batch_file, *args):
    """Build the parameter string for `cmd.exe` so every argument is quoted.

    The whole command is wrapped in one extra pair of quotes, because
    `cmd /c` strips the first and last quote when the line contains more
    than two. What cmd ends up running is:
        "C:\\SVRP\\x.bat" "arg one" "arg two"
    Quoting also protects characters such as & | ( ) ^ inside paths.
    """
    parts = [batch_file, *args]
    quoted = " ".join(f'"{p}"' for p in parts)
    return f'/c "{quoted}"'


def run_batch_elevated(batch_file, *args):
    """Run a batch file as administrator, passing each argument quoted."""
    params = build_cmd_params(batch_file, *args)
    ctypes.windll.shell32.ShellExecuteW(None, "runas", "cmd.exe", params, None, 1)
