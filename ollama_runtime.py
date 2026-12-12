"""Version-controlled Ollama server settings. No system policy changes.

A client cannot change an already running server's prompt cache. The launcher
passes the application configuration to a new foreground Ollama process only.
It never kills an existing server, changes a service, or requests elevation.
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
from urllib.parse import urlsplit

CONFIG=Path(__file__).resolve().with_name("ollama_runtime.json")
CACHE_ENV="LLAMA_ARG_CACHE_RAM"


def load_runtime_config(path=CONFIG):
    data=json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data,dict) or data.get("schema_version")!=1:
        raise ValueError("Unsupported Ollama runtime config schema")
    settings=data.get("ollama")
    if not isinstance(settings,dict):
        raise ValueError("Missing ollama runtime settings")
    limit=settings.get("prompt_cache_mib")
    if type(limit) is not int or not 1<=limit<=65536:
        raise ValueError("prompt_cache_mib must be a positive integer (1..65536 MiB)")
    return {"prompt_cache_mib":limit}


def configured_environment(settings, parent=None):
    """Return a new child environment; never mutate the API client's process."""
    env=dict(os.environ if parent is None else parent)
    env[CACHE_ENV]=str(settings["prompt_cache_mib"])
    return env


def runtime_metadata():
    settings=load_runtime_config()
    return {"config_file":CONFIG.name,
            "prompt_cache_mib_requested":settings["prompt_cache_mib"],
            "server_effective_cache_mib":None,
            "verification":"external-server-setting-not-observable-via-api"}


def local_address(host):
    parsed=urlsplit(host)
    if (parsed.scheme!="http" or parsed.hostname not in ("127.0.0.1","localhost","::1")
            or parsed.username or parsed.password or parsed.path not in ("","/")
            or parsed.query or parsed.fragment):
        raise ValueError("Ollama host must be loopback HTTP")
    return parsed.hostname,parsed.port or 11434


def serve(host="http://127.0.0.1:11434"):
    address=local_address(host)
    settings=load_runtime_config()
    # Never start a second process on a port already in use; do not terminate
    # the desktop app or another owner's process.
    try:
        with socket.create_connection(address,timeout=2):
            pass
    except ConnectionRefusedError:
        pass
    except OSError as exc:
        raise RuntimeError("Cannot establish whether the Ollama port is free: "+str(exc)) from exc
    else:
        raise RuntimeError("Ollama port is already in use. Quit your own Ollama server first, or use its existing configuration. No process was stopped.")
    exe=shutil.which("ollama")
    if not exe:
        raise RuntimeError("ollama executable not found on PATH")
    env=configured_environment(settings)
    hostname,port=address
    env["OLLAMA_HOST"]=("["+hostname+"]" if ":" in hostname else hostname)+":"+str(port)
    print("[Ollama runtime] config="+str(CONFIG),flush=True)
    print("[Ollama runtime] "+CACHE_ENV+"="+env[CACHE_ENV]+" MiB (requested; verify runner cache limit in server output)",flush=True)
    print("[Ollama runtime] OLLAMA_HOST="+env["OLLAMA_HOST"],flush=True)
    return subprocess.run([exe,"serve"],env=env).returncode


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest="command",required=True)
    sub.add_parser("show",help="Show saved settings (not an external server's effective configuration)")
    start=sub.add_parser("serve",help="Start Ollama in foreground with saved application settings")
    start.add_argument("--host",default="http://127.0.0.1:11434")
    args=parser.parse_args(argv)
    try:
        if args.command=="show":
            print(json.dumps(runtime_metadata(),indent=2))
            return 0
        return serve(args.host)
    except (ValueError,OSError,RuntimeError) as exc:
        print("[Ollama runtime] ERROR: "+str(exc),flush=True)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__=="__main__":
    raise SystemExit(main())
