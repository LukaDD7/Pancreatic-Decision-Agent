"""PDAC file-memory RSI research harness."""
import hashlib
from pathlib import Path
_root=Path(__file__).parent
SOURCE_HASH=hashlib.sha256(b''.join(f.name.encode()+f.read_bytes() for f in sorted(_root.glob('*.py')))).hexdigest()
