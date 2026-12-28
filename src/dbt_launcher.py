"""The `dbt` command, made safe against a clock that steps backwards.

dbt skips links for anything stamped before `ManifestLoader.started_at`, to leave
alone what an earlier parse already linked. We always pass --no-partial-parse, so
every node is new, and after a backward step dbt otherwise fails with "unable to
infer all dependencies". Run this file by path with `python -I`, or `src/dbt.py`
hides the `dbt` package.
"""
from dbt.cli.main import cli
from dbt.parser.manifest import ManifestLoader

_original_init = ManifestLoader.__init__


def _init_with_every_node_new(self, *args, **kwargs):
    _original_init(self, *args, **kwargs)
    if not hasattr(self, "started_at"):
        raise RuntimeError("dbt_launcher: this dbt has no ManifestLoader.started_at; update src/dbt_launcher.py")
    self.started_at = 0


ManifestLoader.__init__ = _init_with_every_node_new

if __name__ == "__main__":
    cli()
