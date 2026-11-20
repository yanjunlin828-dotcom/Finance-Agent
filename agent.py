"""Single supported project entry. Run with the isolated baseline Python."""
from pathlib import Path
import sys

if __name__ == '__main__':
    root = Path(__file__).resolve().parent
    sys.path.insert(0, str(root / 'src'))
    if sys.argv[1:2] == ['workbench']:
        from workbench.server import main
        sys.argv.pop(1)
    else:
        from finresearch.interface.cli import main
    main(root)
