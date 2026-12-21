"""Private configuration is deliberately outside the source checkout."""
import json
from pathlib import Path

BASE = Path(__file__).resolve().parent
PRIVATE = BASE.parent / 'private'
RESOURCES = PRIVATE / 'resources'
for item in ['profile.json','resources/mal.xlsx','resources/postnummer.xlsx',
             'resources/lokalgods.txt','resources/tessdata/eng.traineddata','resources/bilder']:
    if not (PRIVATE/item).exists():
        raise RuntimeError(f'Missing private resource: {PRIVATE / item}')
PROFILE = json.loads((PRIVATE/'profile.json').read_text(encoding='utf-8-sig'))
