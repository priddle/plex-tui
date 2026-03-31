#!/usr/bin/env python3
"""Plex TUI — browse and refresh your Plex libraries from the terminal."""

import os
import sys
from pathlib import Path

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical
from textual.reactive import reactive
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    LoadingIndicator,
    Static,
    Tree,
)
from textual import work
from textual.worker import Worker, WorkerState

CONFIG_FILE = Path.home() / ".config" / "plex-tui" / "config.env"


def load_config() -> dict:
    config = {}
    if CONFIG_FILE.exists():
        for line in CONFIG_FILE.read_text().splitlines():
            line = line.strip()
            if line and "=" in line and not line.startswith("#"):
                k, _, v = line.partition("=")
                config[k.strip()] = v.strip()
    # env vars override file
    for key in ("PLEX_URL", "PLEX_TOKEN"):
        if os.environ.get(key):
            config[key] = os.environ[key]
    return config


def save_config(url: str, token: str) -> None:
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(f"PLEX_URL={url}\nPLEX_TOKEN={token}\n")


# ──────────────────────────────────────────────────────────────────────────────
# Setup screen
# ──────────────────────────────────────────────────────────────────────────────

class SetupScreen(ModalScreen):
    """Prompt for Plex URL and token when not configured."""

    DEFAULT_CSS = """
    SetupScreen {
        align: center middle;
    }
    #setup-box {
        background: $surface;
        border: thick $primary;
        padding: 2 4;
        width: 60;
        height: auto;
    }
    #setup-box Label {
        margin-bottom: 1;
    }
    #setup-box Input {
        margin-bottom: 1;
    }
    #setup-buttons {
        margin-top: 1;
        align: center middle;
    }
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="setup-box"):
            yield Label("[bold]Plex Server Setup[/bold]", markup=True)
            yield Label("Plex URL (e.g. http://192.168.1.10:32400)")
            yield Input(placeholder="http://...", id="url-input")
            yield Label("Plex Token")
            yield Input(placeholder="xxxxxxxxxxxxxxxxxxxx", id="token-input", password=True)
            with Horizontal(id="setup-buttons"):
                yield Button("Connect", variant="primary", id="connect-btn")
                yield Button("Cancel", id="cancel-btn")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "connect-btn":
            url = self.query_one("#url-input", Input).value.strip()
            token = self.query_one("#token-input", Input).value.strip()
            if url and token:
                save_config(url, token)
                self.dismiss({"url": url, "token": token})
        elif event.button.id == "cancel-btn":
            self.dismiss(None)


# ──────────────────────────────────────────────────────────────────────────────
# Detail panel
# ──────────────────────────────────────────────────────────────────────────────

class DetailPanel(Static):
    DEFAULT_CSS = """
    DetailPanel {
        height: 100%;
        border: round $primary-darken-2;
        padding: 1 2;
        overflow-y: auto;
    }
    """

    def show(self, text: str) -> None:
        self.update(text)


# ──────────────────────────────────────────────────────────────────────────────
# Main app
# ──────────────────────────────────────────────────────────────────────────────

class PlexTUI(App):
    TITLE = "Plex TUI"
    SUB_TITLE = "Browse & manage your media libraries"

    CSS = """
    #main {
        height: 1fr;
    }
    #left-panel {
        width: 35%;
        border: round $primary-darken-2;
    }
    #right-panel {
        width: 65%;
        padding: 0 1;
    }
    #library-tree {
        height: 1fr;
        overflow-y: auto;
    }
    #items-table {
        height: 1fr;
    }
    #status-bar {
        height: 1;
        background: $surface-darken-1;
        padding: 0 1;
        color: $text-muted;
    }
    #detail {
        height: 30%;
        border: round $primary-darken-2;
        padding: 1 2;
        overflow-y: auto;
        color: $text;
    }
    #items-area {
        height: 70%;
    }
    LoadingIndicator {
        height: 3;
    }
    """

    BINDINGS = [
        Binding("r", "refresh_library", "Refresh Library"),
        Binding("R", "refresh_all", "Refresh All"),
        Binding("s", "setup", "Setup"),
        Binding("q", "quit", "Quit"),
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
    ]

    status_text: reactive[str] = reactive("")

    def __init__(self):
        super().__init__()
        self._plex = None
        self._libraries: list = []
        self._current_library = None
        self._items: list = []

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="main"):
            with Vertical(id="left-panel"):
                yield Label(" Libraries", markup=True)
                yield Tree("Plex", id="library-tree")
            with Vertical(id="right-panel"):
                with Container(id="items-area"):
                    yield DataTable(id="items-table", cursor_type="row")
                yield DetailPanel(id="detail")
        yield Static(id="status-bar", markup=True)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#items-table", DataTable)
        table.add_columns("Title", "Year", "Type", "Added")
        self._try_connect()

    def _try_connect(self) -> None:
        config = load_config()
        if config.get("PLEX_URL") and config.get("PLEX_TOKEN"):
            self._connect(config["PLEX_URL"], config["PLEX_TOKEN"])
        else:
            self.set_status("[yellow]No config found — press [bold]s[/bold] to set up.[/yellow]")

    @work(thread=True)
    def _connect(self, url: str, token: str) -> None:
        from plexapi.server import PlexServer
        from plexapi.exceptions import Unauthorized, NotFound
        import requests

        self.call_from_thread(self.set_status, "[yellow]Connecting to Plex...[/yellow]")
        try:
            plex = PlexServer(url, token, timeout=10)
            self._plex = plex
            libraries = plex.library.sections()
            self._libraries = libraries
            self.call_from_thread(self._populate_tree, libraries, plex.friendlyName)
            self.call_from_thread(
                self.set_status,
                f"[green]Connected to [bold]{plex.friendlyName}[/bold] — {len(libraries)} libraries[/green]",
            )
        except Unauthorized:
            self.call_from_thread(self.set_status, "[red]Unauthorized — check your Plex token.[/red]")
        except Exception as exc:
            self.call_from_thread(self.set_status, f"[red]Connection failed: {exc}[/red]")

    def _populate_tree(self, libraries, server_name: str) -> None:
        tree = self.query_one("#library-tree", Tree)
        tree.clear()
        root = tree.root
        root.set_label(f"[bold]{server_name}[/bold]")
        root.expand()
        for lib in libraries:
            icon = {"movie": "🎬", "show": "📺", "music": "🎵", "photo": "📷"}.get(lib.type, "📁")
            node = root.add(f"{icon} {lib.title}", data=lib)
        if libraries:
            root.children[0].select()

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        lib = event.node.data
        if lib is not None:
            self._current_library = lib
            self._load_items(lib)

    @work(thread=True)
    def _load_items(self, lib) -> None:
        self.call_from_thread(self.set_status, f"[yellow]Loading {lib.title}...[/yellow]")
        try:
            items = lib.all()
            self._items = items
            self.call_from_thread(self._populate_table, items, lib)
        except Exception as exc:
            self.call_from_thread(self.set_status, f"[red]Error loading library: {exc}[/red]")

    def _populate_table(self, items, lib) -> None:
        table = self.query_one("#items-table", DataTable)
        table.clear()
        for item in items:
            year = str(getattr(item, "year", "") or "")
            added = str(getattr(item, "addedAt", ""))[:10] if getattr(item, "addedAt", None) else ""
            table.add_row(
                item.title,
                year,
                item.type.capitalize(),
                added,
                key=str(item.ratingKey),
            )
        count = len(items)
        self.set_status(f"[green]{lib.title}[/green] — {count} item{'s' if count != 1 else ''}")

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.row_key and self._items:
            key = str(event.row_key.value)
            item = next((i for i in self._items if str(i.ratingKey) == key), None)
            if item:
                self._show_detail(item)

    def _show_detail(self, item) -> None:
        detail = self.query_one("#detail", DetailPanel)
        lines = [f"[bold]{item.title}[/bold]"]
        if getattr(item, "year", None):
            lines.append(f"Year: {item.year}")
        if getattr(item, "summary", None):
            summary = item.summary[:300] + ("…" if len(item.summary) > 300 else "")
            lines.append(f"\n{summary}")
        if getattr(item, "rating", None):
            lines.append(f"\nRating: {item.rating}")
        if getattr(item, "duration", None):
            mins = item.duration // 60000
            lines.append(f"Duration: {mins} min")
        if getattr(item, "genres", None):
            genres = ", ".join(g.tag for g in item.genres[:5])
            lines.append(f"Genres: {genres}")
        detail.show("\n".join(lines))

    def action_refresh_library(self) -> None:
        if self._current_library is None:
            self.set_status("[yellow]Select a library first.[/yellow]")
            return
        self._refresh_library(self._current_library)

    @work(thread=True)
    def _refresh_library(self, lib) -> None:
        self.call_from_thread(
            self.set_status, f"[yellow]Refreshing [bold]{lib.title}[/bold]...[/yellow]"
        )
        try:
            lib.update()
            self.call_from_thread(
                self.set_status,
                f"[green]Refresh triggered for [bold]{lib.title}[/bold][/green]",
            )
        except Exception as exc:
            self.call_from_thread(self.set_status, f"[red]Refresh failed: {exc}[/red]")

    def action_refresh_all(self) -> None:
        if not self._libraries:
            self.set_status("[yellow]Not connected.[/yellow]")
            return
        self._refresh_all_libraries()

    @work(thread=True)
    def _refresh_all_libraries(self) -> None:
        self.call_from_thread(self.set_status, "[yellow]Refreshing all libraries...[/yellow]")
        failed = []
        for lib in self._libraries:
            try:
                lib.update()
            except Exception as exc:
                failed.append(f"{lib.title}: {exc}")
        if failed:
            self.call_from_thread(
                self.set_status, f"[red]Some refreshes failed: {', '.join(failed)}[/red]"
            )
        else:
            self.call_from_thread(
                self.set_status,
                f"[green]Refresh triggered for all {len(self._libraries)} libraries[/green]",
            )

    def action_setup(self) -> None:
        def on_done(result):
            if result:
                self._connect(result["url"], result["token"])

        self.push_screen(SetupScreen(), on_done)

    def action_cursor_down(self) -> None:
        table = self.query_one("#items-table", DataTable)
        table.action_scroll_down()

    def action_cursor_up(self) -> None:
        table = self.query_one("#items-table", DataTable)
        table.action_scroll_up()

    def set_status(self, text: str) -> None:
        self.query_one("#status-bar", Static).update(text)


def main():
    PlexTUI().run()


if __name__ == "__main__":
    main()
