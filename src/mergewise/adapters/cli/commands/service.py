"""`mergewise service install`: run the service at login (a launchd agent on macOS, a systemd user unit on Linux).
It writes the file and prints how to start it; it never loads or starts anything itself."""
import os
import plistlib
import sys
from pathlib import Path

from mergewise import config as config_mod

LABEL = "dev.mergewise.service"


def _argv() -> list[str]:
    return [sys.executable, "-m", "mergewise.adapters.cli", "serve"]


def _env(cfg: config_mod.Config, home: Path) -> dict:
    env = {"HOME": str(home), "PATH": os.pathsep.join([str(Path(sys.executable).parent), "/usr/local/bin",
                                                       "/opt/homebrew/bin", "/usr/bin", "/bin"])}
    if cfg.home is not None:
        env["MERGEWISE_HOME"] = str(cfg.home)
    return env


def launchd_plist(cfg: config_mod.Config, home: Path | None = None) -> bytes:
    logs = Path(cfg.data_dir) / "logs"
    return plistlib.dumps({
        "Label": LABEL, "ProgramArguments": _argv(), "RunAtLoad": True, "KeepAlive": True,
        "EnvironmentVariables": _env(cfg, home or Path.home()),
        "StandardOutPath": str(logs / "service.out"), "StandardErrorPath": str(logs / "service.err"),
    })


def systemd_unit(cfg: config_mod.Config) -> str:
    lines = ["[Unit]", "Description=mergewise review service", "After=network-online.target", "",
             "[Service]", f"ExecStart={' '.join(_argv())}", "Restart=on-failure", "RestartSec=10"]
    if cfg.home is not None:
        lines.append(f"Environment=MERGEWISE_HOME={cfg.home}")
    lines += ["", "[Install]", "WantedBy=default.target", ""]
    return "\n".join(lines)


def install(ctx, args, cfg: config_mod.Config) -> int:
    platform = args.platform or sys.platform
    if platform == "darwin" or platform.startswith("linux"):
        (Path(cfg.data_dir) / "logs").mkdir(parents=True, exist_ok=True)  # the service writes its logs here
    if platform == "darwin":
        target = Path(args.dir or "~/Library/LaunchAgents").expanduser()
        target.mkdir(parents=True, exist_ok=True)
        path = target / f"{LABEL}.plist"
        path.write_bytes(launchd_plist(cfg))
        ctx.stdout.write(f"wrote {path}\nstart it: launchctl bootstrap gui/$(id -u) {path}\n")
        return 0
    if platform.startswith("linux"):
        target = Path(args.dir or "~/.config/systemd/user").expanduser()
        target.mkdir(parents=True, exist_ok=True)
        path = target / "mergewise.service"
        path.write_text(systemd_unit(cfg), encoding="utf-8")
        ctx.stdout.write(f"wrote {path}\nstart it: systemctl --user daemon-reload && "
                         "systemctl --user enable --now mergewise\n")
        return 0
    ctx.stdout.write("no service manager template for this platform; run `mergewise serve` from your startup "
                     "items or a scheduled task instead\n")
    return 0
