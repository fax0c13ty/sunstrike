"""Offline reference. Do not import FastAPI, discover projects or start services here."""

import json
import sys
from pathlib import Path


MANUAL = Path(__file__).resolve().with_name("manual")
TOPICS = (
    "start", "cli", "fastapi", "cache", "storage", "queues", "events", "assets",
    "monitoring", "database", "deploy", "recipes", "troubleshooting", "commands", "typescript", "cpp", "api",
)


def add_parser(modes):
    parser = modes.add_parser("docs", help="read the installed reference offline")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("topic", choices=TOPICS, nargs="?", metavar="TOPIC",
                           help=", ".join(TOPICS))
    selection.add_argument("--all", action="store_true", help="print the entire manual")
    selection.add_argument("--path", action="store_true", help="print the installed manual directory")
    parser.add_argument("--json", action="store_true", help="output machine-readable JSON")


def read_topic(topic):
    return (MANUAL / f"{topic}.md").read_text(encoding="utf-8").strip()


def full_text(version, pages):
    return f"# Sunstrike {version}\n\n" + "\n\n---\n\n".join(pages.values()) + "\n"


def show(args):
    if args.path:
        print(json.dumps({"path": str(MANUAL)}) if args.json else MANUAL)
        return
    api = json.loads((MANUAL / "api.json").read_text(encoding="utf-8"))
    version = api["version"]
    pages = {topic: read_topic(topic) for topic in ((args.topic,) if args.topic else TOPICS)}
    titles = {name: page.splitlines()[0].removeprefix("# ") for name, page in pages.items()}
    if args.json:
        data = {"name": "sunstrike", "version": version, "topics": titles}
        if "api" in pages:
            data["signatures"] = api["signatures"]
        if args.topic or args.all:
            data["content"] = pages
        print(json.dumps(data, indent=2))
        return
    if args.topic:
        text = pages[args.topic] + "\n"
    elif args.all:
        text = full_text(version, pages)
    else:
        text = f"Sunstrike {version} | sunstrike docs TOPIC\n\n"
        text += "".join(f"  {key:17}{title}\n" for key, title in titles.items())
        text += "\nUse --json for agents, --all for the full manual or --path for local files.\n"
    # Redirected Windows stdout may otherwise use a legacy code page.
    if hasattr(sys.stdout, "reconfigure") and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    sys.stdout.write(text)
