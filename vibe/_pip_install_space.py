"""Read-only pip destination probe. Run with the installer's Python, env and cwd."""

import json
import os
import sys


def main(args):
    # These are the installed pip's own parser and scheme selection. Internal
    # APIs may change: the parent treats any unsupported result as unknown.
    from pip._internal.commands import create_command
    from pip._internal.commands.install import decide_user_install
    from pip._internal.locations import get_scheme

    opts, _ = create_command("install", isolated="--isolated" in args).parse_args(args)
    if (opts.target_dir or opts.root_path or opts.prefix_path or getattr(opts, "python", None)
            or getattr(opts, "dry_run", False)):
        return None  # Custom schemes, staging or another interpreter.
    user = decide_user_install(opts.use_user_site, isolated_mode=opts.isolated_mode)
    scheme = get_scheme("", user=user, isolated=opts.isolated_mode)
    # Do not assign a whole candidate budget to one of several library roots.
    if scheme.purelib == scheme.platlib and os.path.isabs(scheme.purelib):
        return scheme.purelib
    return None


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1:])))
