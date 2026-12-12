"""Compatibility entry for previously installed shortcuts and desktop integrations."""

import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from coding_agent_desktop import main

    main()
else:
    import coding_agent_desktop

    sys.modules[__name__] = coding_agent_desktop
